# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""File and image validation for the storage module."""

import os
import re
from typing import Callable, Dict, Optional, Tuple

_MAX_FILENAME_LENGTH = 255

# Vector formats: Pillow cannot compress, resize or thumbnail them.
_UNPROCESSABLE_IMAGE_TYPES = frozenset({"svg"})
_NON_ASCII_RE = re.compile(r'[^\x00-\x7F]')

# ---------------------------------------------------------------------------
# Magic-byte validation
# ---------------------------------------------------------------------------

# Minimal fallback checks for extensions where header bytes are well-defined.
# Extensions absent from this table pass through (text formats, etc.).
_MAGIC_CHECKS: Dict[str, Callable[[bytes], bool]] = {
    "jpg":  lambda b: len(b) >= 3 and b[:3] == b"\xff\xd8\xff",
    "jpeg": lambda b: len(b) >= 3 and b[:3] == b"\xff\xd8\xff",
    "png":  lambda b: len(b) >= 8 and b[:8] == b"\x89PNG\r\n\x1a\n",
    "gif":  lambda b: len(b) >= 6 and b[:6] in (b"GIF87a", b"GIF89a"),
    "webp": lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP",
    "pdf":  lambda b: len(b) >= 4 and b[:4] == b"%PDF",
    "zip":  lambda b: len(b) >= 4 and b[:4] == b"PK\x03\x04",
    "docx": lambda b: len(b) >= 4 and b[:4] == b"PK\x03\x04",
    "xlsx": lambda b: len(b) >= 4 and b[:4] == b"PK\x03\x04",
    "pptx": lambda b: len(b) >= 4 and b[:4] == b"PK\x03\x04",
}

# python-magic MIME types accepted per extension.
_MIME_MAP: Dict[str, frozenset] = {
    "jpg":  frozenset({"image/jpeg"}),
    "jpeg": frozenset({"image/jpeg"}),
    "png":  frozenset({"image/png"}),
    "gif":  frozenset({"image/gif"}),
    "webp": frozenset({"image/webp"}),
    "pdf":  frozenset({"application/pdf"}),
    "zip":  frozenset({"application/zip", "application/x-zip-compressed"}),
    "docx": frozenset({
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/zip",
    }),
    "xlsx": frozenset({
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/zip",
    }),
    "pptx": frozenset({
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/zip",
    }),
    "doc":  frozenset({"application/msword", "application/x-ole-storage"}),
    "xls":  frozenset({"application/vnd.ms-excel", "application/x-ole-storage"}),
    "svg":  frozenset({"image/svg+xml", "text/xml", "application/xml", "text/html"}),
    "txt":  frozenset({"text/plain"}),
    "csv":  frozenset({"text/plain", "text/csv", "application/csv"}),
}


def _validate_magic(file_bytes: bytes, ext: str) -> Tuple[bool, str]:
    """Return (ok, error_message). Uses python-magic when available, else fallback table."""
    try:
        import magic as _magic
        mime = _magic.from_buffer(file_bytes[:4096], mime=True)
        allowed = _MIME_MAP.get(ext)
        if allowed is not None and mime not in allowed:
            return False, (
                f"File content does not match extension '.{ext}' "
                f"(detected: {mime})"
            )
        return True, ""
    except ImportError:
        pass
    except Exception:
        pass

    # Fallback: header-byte table
    checker: Optional[Callable[[bytes], bool]] = _MAGIC_CHECKS.get(ext)
    if checker is not None and not checker(file_bytes):
        return False, f"File content does not match extension '.{ext}' (magic-byte mismatch)"
    return True, ""


def _sanitize_filename(filename: str) -> str:
    """Strip path components, null bytes, non-ASCII chars, and enforce length limit."""
    filename = os.path.basename(filename)
    filename = filename.replace('\x00', '')
    filename = _NON_ASCII_RE.sub('_', filename)
    return filename[:_MAX_FILENAME_LENGTH]


def parse_size_string(size_str: str) -> int:
    """
    Convert a human-readable size string to bytes.

    Args:
        size_str: e.g. "5mb", "50mb", "1gb", "500kb"

    Returns:
        Size in bytes
    """
    size_str = size_str.strip().lower()
    units = {"kb": 1024, "mb": 1024 ** 2, "gb": 1024 ** 3, "b": 1}
    for unit, multiplier in units.items():
        if size_str.endswith(unit):
            return int(float(size_str[: -len(unit)].strip()) * multiplier)
    return int(size_str)


def validate_image(file_bytes: bytes, filename: str, config) -> Tuple[bool, str]:
    """
    Validate an image file against configured rules.

    Args:
        file_bytes: Raw file content
        filename: Original filename (used to extract extension)
        config: StorageConfig instance

    Returns:
        (is_valid, error_message) -- error_message is empty string if valid
    """
    allowed_types = [t.strip().lower().lstrip(".") for t in config.image_allowed_types.split(",")]
    max_bytes = parse_size_string(config.image_max_size)

    filename = _sanitize_filename(filename)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in allowed_types:
        return False, f"Image type '.{ext}' not allowed. Allowed: {', '.join(allowed_types)}"
    if ext in _UNPROCESSABLE_IMAGE_TYPES:
        return False, f"'.{ext}' images cannot be processed; store them with upload_file instead"

    ok, magic_err = _validate_magic(file_bytes, ext)
    if not ok:
        return False, magic_err

    if len(file_bytes) > max_bytes:
        return False, (
            f"Image size {len(file_bytes)} bytes exceeds maximum "
            f"{config.image_max_size} ({max_bytes} bytes)"
        )

    return True, ""


def file_extension(name: str) -> str:
    """The lower-case extension of a file name, or "" when it has none."""
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def validate_file(file_bytes: bytes, filename: str, config) -> Tuple[bool, str]:
    """
    Validate a document/file upload against configured rules.

    Args:
        file_bytes: Raw file content
        filename: Original filename (used to extract extension)
        config: StorageConfig instance

    Returns:
        (is_valid, error_message) -- error_message is empty string if valid
    """
    allowed_types = [t.strip().lower().lstrip(".") for t in config.file_allowed_types.split(",")]
    max_bytes = parse_size_string(config.file_max_size)

    filename = _sanitize_filename(filename)
    ext = file_extension(filename)
    if ext not in allowed_types:
        return False, f"File type '.{ext}' not allowed. Allowed: {', '.join(allowed_types)}"

    ok, magic_err = _validate_magic(file_bytes, ext)
    if not ok:
        return False, magic_err

    if len(file_bytes) > max_bytes:
        return False, (
            f"File size {len(file_bytes)} bytes exceeds maximum "
            f"{config.file_max_size} ({max_bytes} bytes)"
        )

    return True, ""
