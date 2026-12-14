from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install", "llm_thread")
class TestMobilePopupViewportTour(HttpCase):
    """MH-1801: Ensure mobile AI popup and composer stay within the visible viewport."""

    browser_size = "390x844"

    def test_mobile_popup_composer_within_viewport_tour(self):
        admin = self.env.ref("base.user_admin")
        env = self.env(user=admin)
        services = env["llm.provider"]._selection_service()
        provider = env["llm.provider"].create(
            {
                "name": "Mobile Popup Tour Provider",
                "service": services[0][0] if services else "dummy",
            }
        )
        model = env["llm.model"].create(
            {
                "name": "mobile-popup-tour-model",
                "provider_id": provider.id,
                "model_use": "chat",
            }
        )
        thread = env["llm.thread"].create(
            {
                "name": "Mobile Popup Thread",
                "provider_id": provider.id,
                "model_id": model.id,
                "user_id": admin.id,
                "tool_ids": [(6, 0, [])],
            }
        )
        for idx in range(1, 10):
            thread.sudo().message_post(
                body=f"MH1801 mobile message #{idx}",
                llm_role="user" if idx % 2 else "assistant",
                author_id=admin.partner_id.id,
            )

        self.start_tour(
            "/web",
            "llm_thread_mobile_popup_viewport_tour",
            login="admin",
        )
