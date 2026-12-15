import base64

from odoo.tests import TransactionCase, tagged

from odoo.addons.llm.tests.test_heic_and_image_normalization import (
    make_synthetic_heic_bytes,
)


@tagged("post_install", "-at_install")
class TestAnthropicMediaFormatting(TransactionCase):
    """MH-1804: Anthropic formatting for normalized HEIC, unavailable notices, and multimodal tool results."""

    def test_heic_and_unavailable_attachment_formatted_for_anthropic(self):
        heic_att = self.env["ir.attachment"].create(
            {
                "name": "rx_photo.heic",
                "datas": base64.b64encode(make_synthetic_heic_bytes()).decode("ascii"),
                "mimetype": "image/heic",
            }
        )
        bad_att = self.env["ir.attachment"].create(
            {
                "name": "corrupt.png",
                "datas": base64.b64encode(b"bad-bytes").decode("ascii"),
                "mimetype": "image/png",
            }
        )
        msg = self.env["mail.message"].create(
            {
                "body": "Read this photo",
                "subtype_id": self.env.ref("llm.mt_user").id,
                "attachment_ids": [(6, 0, [heic_att.id, bad_att.id])],
            }
        )
        formatted = msg.anthropic_format_message(is_multimodal=True)
        image_blocks = [b for b in formatted["content"] if b.get("type") == "image"]
        self.assertEqual(len(image_blocks), 1)
        self.assertEqual(image_blocks[0]["source"]["type"], "base64")
        self.assertEqual(image_blocks[0]["source"]["media_type"], "image/jpeg")
        raw_out = base64.b64decode(image_blocks[0]["source"]["data"])
        self.assertTrue(raw_out.startswith(b"\xff\xd8\xff"))

        text_blocks = [b["text"] for b in formatted["content"] if b.get("type") == "text"]
        self.assertTrue(
            any("corrupt.png" in t and "Attachment unavailable" in t for t in text_blocks),
            text_blocks,
        )

    def test_anthropic_tool_result_includes_multimodal_image_block(self):
        heic_att = self.env["ir.attachment"].create(
            {
                "name": "hist.heic",
                "datas": base64.b64encode(make_synthetic_heic_bytes()).decode("ascii"),
                "mimetype": "image/heic",
            }
        )
        tool_msg = self.env["mail.message"].create(
            {
                "body": "view_thread_attachment",
                "subtype_id": self.env.ref("llm.mt_tool").id,
                "body_json": {
                    "tool_call_id": "toolu_1",
                    "tool_name": "view_thread_attachment",
                    "result": {
                        "attachment_id": heic_att.id,
                        "name": "hist.heic",
                        "content_delivery": "multimodal_image",
                    },
                    "_mh_ai_media_attachments": [
                        {"attachment_id": heic_att.id, "kind": "image"}
                    ],
                },
            }
        )
        formatted = tool_msg.anthropic_format_message(is_multimodal=True)
        self.assertEqual(formatted["role"], "user")
        tool_res = formatted["content"][0]
        self.assertEqual(tool_res["type"], "tool_result")
        self.assertIsInstance(tool_res["content"], list)
        img_blocks = [b for b in tool_res["content"] if b.get("type") == "image"]
        self.assertEqual(len(img_blocks), 1)
        self.assertEqual(img_blocks[0]["source"]["media_type"], "image/jpeg")
