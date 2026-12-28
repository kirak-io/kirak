# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/storage/processors/image_processor.py."""
import pytest

from kirak.storage.processors.image_processor import (
    build_thumbnail_path,
    parse_thumbnail_sizes,
    thumbnail_prefix,
)

PIL_AVAILABLE = True
try:
    from PIL import Image
    import io
    from kirak.storage.processors.image_processor import (
        compress,
        generate_thumbnail_bytes,
        process_image,
        resize_original,
    )
except ImportError:
    PIL_AVAILABLE = False


def _make_jpeg(width=800, height=600) -> bytes:
    """Create a minimal valid JPEG in memory using Pillow."""
    from PIL import Image
    import io
    img = Image.new("RGB", (width, height), color=(100, 150, 200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class TestBuildThumbnailPath:
    def test_jpg_extension_preserved(self):
        assert build_thumbnail_path("images/foo.jpg", "sm") == "images/thumbnails/foo/sm.jpg"

    def test_png_extension_preserved(self):
        assert build_thumbnail_path("images/logo.png", "md") == "images/thumbnails/logo/md.png"

    def test_nested_path(self):
        assert build_thumbnail_path("a/b/c/photo.webp", "lg") == "a/b/c/thumbnails/photo/lg.webp"

    def test_no_extension(self):
        assert build_thumbnail_path("images/photo", "sm") == "images/thumbnails/photo/sm"

    def test_path_with_dots_in_directory(self):
        # Dot in a directory component must not confuse the split
        result = build_thumbnail_path("v1.0/photo.jpg", "thumb")
        assert result == "v1.0/thumbnails/photo/thumb.jpg"

    def test_root_file(self):
        assert build_thumbnail_path("me.jpg", "sm") == "thumbnails/me/sm.jpg"

    def test_custom_name_lands_in_the_image_folder(self):
        assert (build_thumbnail_path("images/avatars/me.jpg", "banner_custom")
                == "images/avatars/thumbnails/me/banner_custom.jpg")

    def test_dotfile_keeps_its_own_folder(self):
        # ".env" has no stem: it must not share a folder with other dotfiles
        assert build_thumbnail_path("dir/.env", "sm") == "dir/thumbnails/.env/sm"


class TestThumbnailPrefix:
    def test_prefix_is_the_image_folder(self):
        assert thumbnail_prefix("images/avatars/me.jpg") == "images/avatars/thumbnails/me/"

    def test_prefix_holds_every_variant(self):
        prefix = thumbnail_prefix("images/avatars/me.jpg")
        assert build_thumbnail_path("images/avatars/me.jpg", "banner_custom").startswith(prefix)
        assert build_thumbnail_path("images/avatars/me.jpg", "sm").startswith(prefix)

    def test_prefix_ends_with_slash_so_sibling_images_do_not_match(self):
        # The folder of "me" must not hold the variants of "me2"
        assert not build_thumbnail_path("images/me2.jpg", "sm").startswith(thumbnail_prefix("images/me.jpg"))


class TestParseThumbnailSizes:
    def test_single_size(self):
        result = parse_thumbnail_sizes("sm:100x100")
        assert result == [{"name": "sm", "width": 100, "height": 100}]

    def test_multiple_sizes(self):
        result = parse_thumbnail_sizes("sm:100x100,md:300x300,lg:600x600")
        assert len(result) == 3
        assert result[0] == {"name": "sm", "width": 100, "height": 100}
        assert result[2] == {"name": "lg", "width": 600, "height": 600}

    def test_whitespace_around_commas(self):
        result = parse_thumbnail_sizes(" sm:100x100 , md:300x300 ")
        assert len(result) == 2
        assert result[0]["name"] == "sm"

    def test_invalid_entry_skipped(self):
        result = parse_thumbnail_sizes("sm:100x100,bad_entry,md:300x300")
        assert len(result) == 2

    def test_empty_string_returns_empty(self):
        assert parse_thumbnail_sizes("") == []

    def test_names_preserved(self):
        result = parse_thumbnail_sizes("thumb:80x80")
        assert result[0]["name"] == "thumb"


@pytest.mark.skipif(not PIL_AVAILABLE, reason="Pillow not installed")
class TestCompress:
    def test_compress_returns_bytes(self):
        src = _make_jpeg()
        out = compress(src, "photo.jpg", quality=80)
        assert isinstance(out, bytes)
        assert len(out) > 0

    def test_compress_lower_quality_reduces_size(self):
        src = _make_jpeg(1000, 1000)
        high = compress(src, "photo.jpg", quality=95)
        low = compress(src, "photo.jpg", quality=10)
        assert len(low) < len(high)


@pytest.mark.skipif(not PIL_AVAILABLE, reason="Pillow not installed")
class TestResizeOriginal:
    def test_image_within_bounds_unchanged(self):
        src = _make_jpeg(100, 100)
        out = resize_original(src, "photo.jpg", max_width=200, max_height=200)
        assert out == src  # unchanged bytes returned

    def test_oversized_image_is_shrunk(self):
        from PIL import Image
        import io
        src = _make_jpeg(3000, 2000)
        out = resize_original(src, "photo.jpg", max_width=2000, max_height=2000)
        img = Image.open(io.BytesIO(out))
        assert img.width <= 2000
        assert img.height <= 2000

    def test_aspect_ratio_preserved(self):
        from PIL import Image
        import io
        # 4:1 aspect ratio image
        src = _make_jpeg(4000, 1000)
        out = resize_original(src, "photo.jpg", max_width=2000, max_height=2000)
        img = Image.open(io.BytesIO(out))
        ratio = img.width / img.height
        assert abs(ratio - 4.0) < 0.1


@pytest.mark.skipif(not PIL_AVAILABLE, reason="Pillow not installed")
class TestGenerateThumbnailBytes:
    def test_returns_bytes(self):
        src = _make_jpeg(800, 600)
        out = generate_thumbnail_bytes(src, "photo.jpg", width=100, height=100)
        assert isinstance(out, bytes)
        assert len(out) > 0

    def test_thumbnail_fits_within_target(self):
        from PIL import Image
        import io
        src = _make_jpeg(800, 600)
        out = generate_thumbnail_bytes(src, "photo.jpg", width=100, height=100)
        img = Image.open(io.BytesIO(out))
        assert img.width <= 100
        assert img.height <= 100


@pytest.mark.skipif(not PIL_AVAILABLE, reason="Pillow not installed")
class TestProcessImage:
    class MockConfig:
        image_compress_quality = 85
        image_max_width = 2000
        image_max_height = 2000

    def test_returns_bytes_and_filename(self):
        src = _make_jpeg()
        out_bytes, out_name = process_image(src, "photo.jpg", self.MockConfig())
        assert isinstance(out_bytes, bytes)
        assert out_name == "photo.jpg"

    def test_oversized_image_is_capped(self):
        from PIL import Image
        import io
        src = _make_jpeg(4000, 3000)
        out_bytes, _ = process_image(src, "photo.jpg", self.MockConfig())
        img = Image.open(io.BytesIO(out_bytes))
        assert img.width <= 2000
        assert img.height <= 2000

    def test_animated_gif_keeps_every_frame(self):
        from PIL import Image
        import io
        frames = [Image.new("RGB", (20, 20), (i * 80, 0, 0)) for i in range(3)]
        buf = io.BytesIO()
        frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:])
        out_bytes, _ = process_image(buf.getvalue(), "anim.gif", self.MockConfig())
        assert Image.open(io.BytesIO(out_bytes)).n_frames == 3
