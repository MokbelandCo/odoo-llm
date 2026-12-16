from datetime import timedelta

from odoo import fields
from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install", "llm_thread")
class TestMessageGroupingTour(HttpCase):
    """MH-1644: Alternating authors with same llm_role must not be squashed."""

    def test_alternating_authors_same_user_role_not_squashed(self):
        admin = self.env.ref("base.user_admin")
        env = self.env(user=admin)
        services = env["llm.provider"]._selection_service()
        provider = env["llm.provider"].create(
            {
                "name": "Grouping Tour Provider",
                "service": services[0][0] if services else "dummy",
            }
        )
        model = env["llm.model"].create(
            {
                "name": "grouping-tour-model",
                "provider_id": provider.id,
                "model_use": "chat",
            }
        )
        dr_john = env["res.partner"].create({"name": "Dr John"})
        thread = env["llm.thread"].create(
            {
                "name": "MH-1644 Grouping Thread",
                "provider_id": provider.id,
                "model_id": model.id,
                "user_id": admin.id,
                "tool_ids": [(6, 0, [])],
            }
        )

        # Create alternating user messages 5 seconds apart (close enough to squash
        # if author comparison were bypassed).
        base_dt = fields.Datetime.now() - timedelta(seconds=30)
        msg_specs = [
            ("MH1644_ADMIN_1", "user", admin.partner_id.id, 0),
            ("MH1644_DRJOHN_1", "user", dr_john.id, 5),
            ("MH1644_ADMIN_2", "user", admin.partner_id.id, 10),
            ("MH1644_ADMIN_3_SQUASH", "user", admin.partner_id.id, 15),
            ("MH1644-ASSISTANT-1", "assistant", False, 20),
        ]
        for body, role, author_id, offset in msg_specs:
            msg = thread.sudo().message_post(
                body=body,
                llm_role=role,
                author_id=author_id,
            )
            msg.sudo().write({"date": base_dt + timedelta(seconds=offset)})

        action = self.env.ref("llm_thread.action_llm_chat")
        url = f"/web#action={action.id}&active_id=llm.thread_{thread.id}"
        self.start_tour(url, "llm_thread_message_grouping_tour", login="admin")
