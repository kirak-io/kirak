# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Image processing utilities: compress, resize, and thumbnail generation."""

import io
import re
from typing import Any, Dict, List, Optional, Tuple

# A thumbnail name becomes a path segment, so "/", "." and ".." are refused.
THUMBNAIL_NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]+")


def _open_image(file_bytes: bytes):
    """Open image bytes with Pillow."""
    from PIL import Image
    return Image.open(io.BytesIO(file_bytes))


def _to_bytes(image, fmt: str, quality: int = 85) -> bytes:
    """Serialize a Pillow image back to bytes."""
    buf = io.BytesIO()
    # Ensure correct format string for Pillow
    fmt = fmt.upper()
    if fmt == "JPG":
        fmt = "JPEG"
    save_kwargs: Dict[str, Any] = {}
    if fmt in ("JPEG",):
        save_kwargs["quality"] = quality
        save_kwargs["optimize"] = True
        # JPEG does not support transparency -- convert to RGB
        if image.mode in ("RGBA", "P"):
            image = image.convert("RGB")
    elif fmt == "PNG":
        save_kwargs["optimize"] = True
    elif fmt == "WEBP":
        save_kwargs["quality"] = quality
    image.save(buf, format=fmt, **save_kwargs)
    return buf.getvalue()


def _detect_format(filename: str) -> str:
    """Derive Pillow format string from filename extension."""
    ext = filename.rsplit(".", 1)[-1].upper() if "." in filename else "JPEG"
    if ext == "JPG":
        ext = "JPEG"
    return ext


def compress(file_bytes: bytes, filename: str, quality: int = 85) -> bytes:
    """
    Compress an image to the given quality.

    Args:
        file_bytes: Raw image bytes
        filename: Original filename (used to detect format)
        quality: Compression quality 1-100 (default 85)

    Returns:
        Compressed image bytes
    """
    image = _open_image(file_bytes)
    fmt = _detect_format(filename)
    return _to_bytes(image, fmt, quality)


def resize_original(file_bytes: bytes, filename: str, max_width: int, max_height: int) -> bytes:
    """
    Scale an image down to fit within max_width x max_height.

    Never upscales. Preserves aspect ratio. Does not crop.

    Args:
        file_bytes: Raw image bytes
        filename: Original filename
        max_width: Maximum width in pixels
        max_height: Maximum height in pixels

    Returns:
        Resized (or original if already within bounds) image bytes
    """
    from PIL import Image

    image = _open_image(file_bytes)
    w, h = image.size

    if w <= max_width and h <= max_height:
        # Already within bounds -- return unchanged bytes
        return file_bytes

    image.thumbnail((max_width, max_height), Image.LANCZOS)
    fmt = _detect_format(filename)
    return _to_bytes(image, fmt)


def parse_thumbnail_sizes(sizes_str: str) -> List[Dict[str, Any]]:
    """
    Parse the storage.default_thumbnails setting (kirak.json) into a sizes list.

    Args:
        sizes_str: e.g. "sm:100x100,md:300x300,lg:600x600"

    Returns:
        [{"name": "sm", "width": 100, "height": 100}, ...]
    """
    sizes = []
    for part in sizes_str.split(","):
        part = part.strip()
        if ":" not in part or "x" not in part:
            continue
        name, dimensions = part.split(":", 1)
        w_str, h_str = dimensions.lower().split("x", 1)
        sizes.append({
            "name": name.strip(),
            "width": int(w_str.strip()),
            "height": int(h_str.strip()),
        })
    return sizes


def generate_thumbnail_bytes(
    file_bytes: bytes,
    filename: str,
    width: int,
    height: int,
    quality: int = 85,
) -> bytes:
    """
    Generate a single thumbnail from image bytes.

    Strategy: fit-within (no crop, no distortion, aspect ratio preserved).
    Uses Pillow's Image.thumbnail() which never upscales.

    Args:
        file_bytes: Raw image bytes
        filename: Original filename (for format detection)
        width: Target max width
        height: Target max height
        quality: Compression quality

    Returns:
        Thumbnail image bytes
    """
    from PIL import Image

    image = _open_image(file_bytes)
    image.thumbnail((width, height), Image.LANCZOS)
    fmt = _detect_format(filename)
    return _to_bytes(image, fmt, quality)


def _split_filename(filename: str) -> Tuple[str, str]:
    # A leading dot is not an extension: ".env" keeps its whole name as the stem.
    stem, dot, ext = filename.rpartition(".")
    if not dot or not stem:
        return filename, ""
    return stem, ext


def thumbnail_prefix(original_path: str) -> str:
    """
    Folder that holds every thumbnail of original_path, at any size.

    Example:
        "images/avatars/me.jpg"  ->  "images/avatars/thumbnails/me/"

    Deleting an image removes everything under this prefix, so variants of sizes that
    are no longer in kirak.json are removed too. The trailing slash keeps "me" from
    matching the folder of "me2".
    """
    directory, _, filename = original_path.rpartition("/")
    stem, _ = _split_filename(filename)
    if directory:
        return f"{directory}/thumbnails/{stem}/"
    return f"thumbnails/{stem}/"


def build_thumbnail_path(original_path: str, name: str) -> str:
    """
    Derive the storage path for one thumbnail of original_path.

    Example:
        "images/articles/abc.jpg", "sm"  ->  "images/articles/thumbnails/abc/sm.jpg"

    Args:
        original_path: Full logical path of the original image
        name: Thumbnail size name (validated by THUMBNAIL_NAME_PATTERN before upload)

    Returns:
        Thumbnail path string
    """
    _, ext = _split_filename(original_path.rpartition("/")[2])
    thumb_name = f"{name}.{ext}" if ext else name
    return f"{thumbnail_prefix(original_path)}{thumb_name}"


def process_image(
    file_bytes: bytes,
    filename: str,
    config,
) -> Tuple[bytes, str]:
    """
    Run the full processing pipeline on an uploaded image:
    compress -> resize original.

    Args:
        file_bytes: Raw uploaded image bytes
        filename: Original filename
        config: StorageConfig instance

    Returns:
        (processed_bytes, filename) -- filename unchanged, bytes updated
    """
    # Re-encoding keeps only the first frame, so animated images are stored as uploaded.
    if getattr(_open_image(file_bytes), "is_animated", False):
        return file_bytes, filename

    # Step 1: Compress
    processed = compress(file_bytes, filename, config.image_compress_quality)

    # Step 2: Resize original (cap dimensions)
    processed = resize_original(
        processed,
        filename,
        config.image_max_width,
        config.image_max_height,
    )

    return processed, filename
