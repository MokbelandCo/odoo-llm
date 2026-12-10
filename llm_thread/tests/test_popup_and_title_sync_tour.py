from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install", "llm_thread")
class TestPopupAndTitleSyncTour(HttpCase):
    """MH-1645 & MH-1647: Full-screen <-> popup handoff and live title update across views."""

    def test_popup_handoff_and_live_title_update_tour(self):
        admin = self.env.ref("base.user_admin")
        env = self.env(user=admin)
        services = env["llm.provider"]._selection_service()
        provider = env["llm.provider"].create(
            {
                "name": "Popup Tour Provider",
                "service": services[0][0] if services else "dummy",
            }
        )
        model = env["llm.model"].create(
            {
                "name": "popup-tour-model",
                "provider_id": provider.id,
                "model_use": "chat",
            }
        )
        thread = env["llm.thread"].create(
            {
                "name": "Original Popup Thread",
                "provider_id": provider.id,
                "model_id": model.id,
                "user_id": admin.id,
                "tool_ids": [(6, 0, [])],
            }
        )
        thread.sudo().message_post(
            body="MH1645_HISTORY_MSG",
            llm_role="user",
            author_id=admin.partner_id.id,
        )

        action = self.env.ref("llm_thread.action_llm_chat")
        url = f"/web#action={action.id}&active_id=llm.thread_{thread.id}"
        self.start_tour(url, "llm_thread_popup_and_title_sync_tour", login="admin")
