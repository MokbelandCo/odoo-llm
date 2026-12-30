from odoo.tests import HttpCase, tagged

from .common import patch_dummy_provider


@tagged("post_install", "-at_install", "llm_thread")
class TestChatSendAndAttachmentsTour(HttpCase):
    """MH-1836: Real browser regression tests for LLM text send, attachments, and SSE insertion."""

    def _setup_threads(self):
        patch_dummy_provider(self)
        admin = self.env.ref("base.user_admin")
        env = self.env(user=admin)
        provider = env["llm.provider"].create(
            {
                "name": "MH-1836 Dummy Provider",
                "service": "dummy",
            }
        )
        model = env["llm.model"].create(
            {
                "name": "mh1836-dummy-multimodal",
                "provider_id": provider.id,
                "model_use": "multimodal",
                "default": True,
            }
        )
        env["llm.thread"].search([("user_id", "=", admin.id)]).unlink()
        primary = env["llm.thread"].create(
            {
                "name": "MH-1836 Primary Thread",
                "provider_id": provider.id,
                "model_id": model.id,
                "user_id": admin.id,
                "tool_ids": [(6, 0, [])],
            }
        )
        secondary = env["llm.thread"].create(
            {
                "name": "MH-1836 Secondary Thread",
                "provider_id": provider.id,
                "model_id": model.id,
                "user_id": admin.id,
                "tool_ids": [(6, 0, [])],
            }
        )
        return env, primary, secondary

    def test_chat_send_text_and_attachments_tour(self):
        env, primary, _secondary = self._setup_threads()
        action = env.ref("llm_thread.action_llm_chat")
        url = f"/web#action={action.id}&active_id=llm.thread_{primary.id}"

        self.start_tour(url, "llm_thread_send_and_attachments_tour", login="admin")

        # Verify persisted DB records for all 4 sends (text, txt-only, text+png, text+pdf)
        messages = env["mail.message"].sudo().search(
            [
                ("model", "=", "llm.thread"),
                ("res_id", "=", primary.id),
                ("llm_role", "=", "user"),
            ],
            order="id asc",
        )
        self.assertEqual(
            len(messages),
            4,
            f"Expected 4 persisted user messages, got {len(messages)}: {messages.mapped('body')}",
        )
        assistant_messages = env["mail.message"].sudo().search(
            [
                ("model", "=", "llm.thread"),
                ("res_id", "=", primary.id),
                ("llm_role", "=", "assistant"),
            ],
        )
        self.assertEqual(len(assistant_messages), 4)

        all_att_names = sorted(messages.mapped("attachment_ids.name"))
        self.assertEqual(
            all_att_names,
            ["mh1836_doc.pdf", "mh1836_image.png", "mh1836_only.txt"],
        )

        # Verify to_store_format() includes attachment metadata for Odoo 17 mail.store
        pdf_msg = messages.filtered(lambda m: "MH1836_TEXT_AND_PDF" in (m.body or ""))
        self.assertEqual(len(pdf_msg), 1)
        payload = pdf_msg.to_store_format()
        att_list = payload.get("attachments") or payload.get("attachment_ids") or []
        att_names_in_store = [a["name"] for a in att_list if isinstance(a, dict)]
        self.assertIn("mh1836_doc.pdf", att_names_in_store)

    def test_chat_send_text_and_attachments_debug_assets_tour(self):
        env, primary, _secondary = self._setup_threads()
        action = env.ref("llm_thread.action_llm_chat")
        url = f"/web?debug=assets#action={action.id}&active_id=llm.thread_{primary.id}"

        self.start_tour(url, "llm_thread_send_and_attachments_tour", login="admin")

    def test_popup_send_and_normal_chatter_tour(self):
        env, primary, _secondary = self._setup_threads()
        self.start_tour("/web", "llm_thread_popup_send_and_chatter_tour", login="admin")

        popup_msgs = env["mail.message"].sudo().search(
            [
                ("model", "=", "llm.thread"),
                ("llm_role", "=", "user"),
                ("body", "ilike", "MH1836_POPUP_TEXT"),
            ]
        )
        self.assertEqual(len(popup_msgs), 1)

        # Confirm regular non-LLM chatter message_post remains unaffected
        partner = env["res.partner"].create({"name": "MH-1836 Regular Chatter Partner"})
        chatter_msg = partner.message_post(body="Regular chatter note MH-1836")
        self.assertEqual(chatter_msg.model, "res.partner")
        self.assertFalse(chatter_msg.llm_role)
