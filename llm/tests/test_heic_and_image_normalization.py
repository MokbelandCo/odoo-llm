import base64
import io

from PIL import Image

from odoo.tests import TransactionCase, tagged

from odoo.addons.llm.models.llm_image_utils import (
    clear_image_normalization_cache,
    detect_image_mimetype,
    prepare_image_bytes,
)


def make_synthetic_heic_bytes(width=40, height=20, color=(20, 120, 220), mode="RGB", orientation=None):
    """Generate a genuine ISO BMFF HEIC image using pillow-heif (not a renamed JPEG)."""
    import pillow_heif

    pillow_heif.register_heif_opener()
    img = Image.new(mode, (width, height), color=color)
    buf = io.BytesIO()
    save_kwargs = {"format": "HEIF"}
    if orientation is not None:
        exif = img.getexif()
        exif[274] = orientation  # EXIF Orientation tag
        save_kwargs["exif"] = exif.tobytes()
    img.save(buf, **save_kwargs)
    return buf.getvalue()


def make_synthetic_png_bytes(width=16, height=16, color=(200, 40, 40)):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


@tagged("post_install", "-at_install")
class TestHeicAndImageNormalization(TransactionCase):
    """MH-1804: HEIC/HEIF normalization, bounds, caching, and zero silent omissions."""

    def setUp(self):
        super().setUp()
        clear_image_normalization_cache()

    def _create_attachment(self, name, raw_bytes, mimetype):
        return self.env["ir.attachment"].create(
            {
                "name": name,
                "datas": base64.b64encode(raw_bytes).decode("ascii"),
                "mimetype": mimetype,
            }
        )

    def test_synthetic_heic_detected_and_normalized_to_jpeg(self):
        heic_bytes = make_synthetic_heic_bytes(width=48, height=24, mode="RGB")
        # Genuine ISO BMFF ftyp box, NOT a renamed JPEG
        self.assertEqual(heic_bytes[4:8], b"ftyp")
        self.assertFalse(heic_bytes.startswith(b"\xff\xd8\xff"))
        self.assertEqual(detect_image_mimetype(heic_bytes), "image/heic")

        att = self._create_attachment("iphone_photo.heic", heic_bytes, "image/heic")
        res = self.env["mail.message"]._prepare_attachment_image(att)
        self.assertEqual(res["status"], "ready", res)
        self.assertTrue(res["normalized"])
        self.assertEqual(res["mimetype"], "image/jpeg")
        decoded = base64.b64decode(res["data"])
        self.assertTrue(decoded.startswith(b"\xff\xd8\xff"))
        # Original attachment is preserved untouched
        self.assertEqual(att.mimetype, "image/heic")
        self.assertEqual(att.raw, heic_bytes)

    def test_synthetic_heic_alpha_normalized_to_png_and_orientation_respected(self):
        # 40x20 with EXIF orientation=6 (rotate 90 CW -> 20x40)
        heic_rot = make_synthetic_heic_bytes(
            width=40, height=20, mode="RGB", orientation=6
        )
        res_rot = prepare_image_bytes(heic_rot, "image/heic")
        self.assertEqual(res_rot["status"], "ready", res_rot)
        decoded = Image.open(io.BytesIO(base64.b64decode(res_rot["data"])))
        self.assertEqual(decoded.size, (20, 40))

        # RGBA HEIC preserves alpha as PNG
        heic_alpha = make_synthetic_heic_bytes(
            width=24, height=24, color=(10, 200, 50, 128), mode="RGBA"
        )
        res_alpha = prepare_image_bytes(heic_alpha, "image/heic")
        self.assertEqual(res_alpha["status"], "ready", res_alpha)
        self.assertEqual(res_alpha["mimetype"], "image/png")
        self.assertTrue(base64.b64decode(res_alpha["data"]).startswith(b"\x89PNG\r\n\x1a\n"))

    def test_normalization_cache_reuses_result_without_redecoding(self):
        from unittest.mock import patch

        heic_bytes = make_synthetic_heic_bytes(width=32, height=32)
        att = self._create_attachment("cached.heic", heic_bytes, "image/heic")
        first = self.env["mail.message"]._prepare_attachment_image(att)
        self.assertEqual(first["status"], "ready")
        with patch(
            "odoo.addons.llm.models.llm_image_utils._decode_and_normalize_heif",
            side_effect=AssertionError("Should have hit normalization cache"),
        ):
            second = self.env["mail.message"]._prepare_attachment_image(att)
        self.assertEqual(second["status"], "ready")
        self.assertEqual(first, second)

    def test_no_silent_omission_for_invalid_corrupt_empty_oversized_and_unknown(self):
        Message = self.env["mail.message"]
        valid_png = self._create_attachment("ok.png", make_synthetic_png_bytes(), "image/png")
        valid_heic = self._create_attachment("ok.heic", make_synthetic_heic_bytes(), "image/heic")
        fake_jpeg = self._create_attachment("fake.jpg", b"not actually a jpeg", "image/jpeg")
        corrupt_heic = self._create_attachment(
            "broken.heic", b"\x00\x00\x00\x18ftypheic" + b"\x00" * 32, "image/heic"
        )
        empty_img = self._create_attachment("empty.png", b"", "image/png")
        unsupported_img = self._create_attachment("weird.bmp", b"BM" + b"\x00" * 20, "image/bmp")
        unknown_bin = self._create_attachment("archive.zip", b"PK\x03\x04dummy", "application/zip")

        msg = Message.create(
            {
                "body": "Mixed attachments",
                "attachment_ids": [
                    (6, 0, [
                        valid_png.id,
                        valid_heic.id,
                        fake_jpeg.id,
                        corrupt_heic.id,
                        empty_img.id,
                        unsupported_img.id,
                        unknown_bin.id,
                    ])
                ],
            }
        )

        # Valid PNG and HEIC are accepted as prepared image attachments
        images = msg._get_image_attachments()
        self.assertEqual({item["attachment_id"] for item in images}, {valid_png.id, valid_heic.id})

        # Every single invalid/corrupt/empty/unsupported/unknown file is surfaced (ZERO silent skips)
        unsupported = msg._get_unsupported_attachments("openai", is_multimodal=True)
        self.assertEqual(
            {entry["attachment_id"] for entry in unsupported},
            {fake_jpeg.id, corrupt_heic.id, empty_img.id, unsupported_img.id, unknown_bin.id},
        )
        issues = msg._get_attachment_issues_for_llm(is_multimodal=True)
        issue_names = {entry["name"] for entry in issues}
        self.assertEqual(
            issue_names,
            {"fake.jpg", "broken.heic", "empty.png", "weird.bmp", "archive.zip"},
        )

    def test_oversized_and_pixel_bounds_rejected_explicitly(self):
        png_bytes = make_synthetic_png_bytes(width=100, height=100)
        too_large = prepare_image_bytes(png_bytes, "image/png", max_bytes=10)
        self.assertEqual(too_large["status"], "error")
        self.assertEqual(too_large["error_code"], "too_large")

        too_many_pixels = prepare_image_bytes(png_bytes, "image/png", max_pixels=500)
        self.assertEqual(too_many_pixels["status"], "error")
        self.assertEqual(too_many_pixels["error_code"], "decompression_bomb")
