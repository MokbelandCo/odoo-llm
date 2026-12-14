import base64
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.llm.tests.test_heic_and_image_normalization import (
    make_synthetic_heic_bytes,
    make_synthetic_png_bytes,
)


@tagged("post_install", "-at_install")
class TestAudioAndMixedAttachments(TransactionCase):
    """MH-1804: Paperclip/legacy audio -> batch STT fallback, explicit analyze gating, mixed turns."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = cls.env["llm.provider"].create(
            {"name": "MH1804 Test OpenAI", "service": "openai"}
        )
        cls.vision_model = cls.env["llm.model"].create(
            {
                "name": "gpt-4.1",
                "provider_id": cls.provider.id,
                "model_use": "multimodal",
                "active": True,
            }
        )
        cls.audio_model = cls.env["llm.model"].create(
            {
                "name": "gpt-4o-audio-preview",
                "provider_id": cls.provider.id,
                "model_use": "multimodal",
                "active": True,
            }
        )
        cls.stt_model = cls.env["llm.model"].create(
            {
                "name": "gpt-4o-transcribe",
                "provider_id": cls.provider.id,
                "model_use": "transcription",
                "active": True,
            }
        )
        cls.thread = cls.env["llm.thread"].create(
            {
                "name": "MH1804 Audio Thread",
                "provider_id": cls.provider.id,
                "model_id": cls.vision_model.id,
            }
        )

    def _att(self, name, raw_bytes, mimetype, description=""):
        return self.env["ir.attachment"].create(
            {
                "name": name,
                "datas": base64.b64encode(raw_bytes).decode("ascii"),
                "mimetype": mimetype,
                "res_model": "llm.thread",
                "res_id": self.thread.id,
                "description": description,
            }
        )

    def test_paperclip_mp3_and_legacy_native_audio_use_batch_stt(self):
        mp3_att = self._att("Voice-20261214.mp3", b"ID3fake-mp3-payload", "audio/mpeg")
        with patch.object(
            type(self.stt_model),
            "transcribe",
            return_value={"text": "Check patient chart"},
        ) as mock_transcribe:
            merged_body = self.thread._transcribe_incoming_audio_attachments(
                [mp3_att.id], "Typed prefix:"
            )

        mock_transcribe.assert_called_once()
        # Typed text preserved, transcript appended
        self.assertIn("Typed prefix:", merged_body)
        self.assertIn("Check patient chart", merged_body)
        # Original attachment preserved with dictation + STT provenance
        self.assertTrue(mp3_att.exists())
        self.assertIn("llm_media_role=dictation", mp3_att.description or "")
        self.assertIn("llm_stt_model=gpt-4o-transcribe", mp3_att.description or "")

    def test_explicit_analyze_remains_capability_gated_and_switches_with_model(self):
        analyze_att = self._att(
            "clip.mp3", b"ID3fake-mp3", "audio/mpeg", description="llm_media_role=analyze"
        )
        # Vision-only GPT-4.1 flags explicit analyze audio as unsupported
        msg = self.env["mail.message"].create(
            {
                "body": "Analyze tone",
                "attachment_ids": [(6, 0, [analyze_att.id])],
            }
        )
        vision_caps = self.vision_model.get_media_capabilities()
        vision_unsupported = msg._get_unsupported_attachments("openai", media_capabilities=vision_caps)
        self.assertIn(analyze_att.id, [e["attachment_id"] for e in vision_unsupported])

        # Switching to direct-audio-capable model allows explicit analyze
        audio_caps = self.audio_model.get_media_capabilities()
        audio_unsupported = msg._get_unsupported_attachments("openai", media_capabilities=audio_caps)
        self.assertNotIn(analyze_att.id, [e["attachment_id"] for e in audio_unsupported])

    def test_stt_failure_is_not_swallowed(self):
        webm_att = self._att("note.webm", b"\x1a\x45\xdf\xa3fake-webm", "audio/webm")
        with patch.object(
            type(self.thread),
            "transcribe_voice_note",
            side_effect=UserError("STT endpoint unreachable"),
        ):
            with self.assertRaises(UserError) as ctx:
                self.thread._transcribe_incoming_audio_attachments([webm_att.id], "")
            self.assertIn("STT endpoint unreachable", str(ctx.exception))

        # Empty transcript with no typed text also raises UserError (never silently sends empty prompt)
        with patch.object(
            type(self.thread),
            "transcribe_voice_note",
            return_value={"text": "   ", "model_name": "gpt-4o-transcribe"},
        ):
            with self.assertRaises(UserError):
                self.thread._transcribe_incoming_audio_attachments([webm_att.id], "")

    def test_validate_chat_attachments_accepts_heic_and_reports_mixed_unsupported(self):
        heic_att = self._att("scan.heic", make_synthetic_heic_bytes(), "image/heic")
        png_att = self._att("chart.png", make_synthetic_png_bytes(), "image/png")
        zip_att = self._att("bundle.zip", b"PK\x03\x04", "application/zip")

        valid_ids = self.thread._validate_chat_attachments(
            [heic_att.id, png_att.id, zip_att.id]
        )
        self.assertEqual(set(valid_ids), {heic_att.id, png_att.id, zip_att.id})

        msg = self.env["mail.message"].create(
            {
                "body": "Mixed files",
                "attachment_ids": [(6, 0, valid_ids)],
            }
        )
        caps = self.vision_model.get_media_capabilities()
        unsupported = msg._get_unsupported_attachments("openai", media_capabilities=caps)
        self.assertEqual([e["attachment_id"] for e in unsupported], [zip_att.id])
        self.assertEqual(
            {item["attachment_id"] for item in msg._get_image_attachments()},
            {heic_att.id, png_att.id},
        )
