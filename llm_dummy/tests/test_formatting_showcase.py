import time

from odoo.tests import HttpCase, TransactionCase, tagged

from ..showcase import SHOWCASE_MARKDOWN, SHOWCASE_REQUEST, create_showcase_thread


@tagged("post_install", "-at_install")
class TestFormattingShowcase(TransactionCase):
    def test_streamed_answer_equals_posted_answer(self):
        thread = create_showcase_thread(self.env)
        posted = thread.message_ids.filtered(lambda m: m.llm_role == "assistant")[:1]
        self.assertEqual(posted.body_json["llm_markdown"], SHOWCASE_MARKDOWN)

        events = list(thread.generate(user_message_body=SHOWCASE_REQUEST))
        streamed = thread.message_ids.filtered(lambda m: m.llm_role == "assistant")[:1]
        self.assertNotEqual(streamed, posted)
        self.assertEqual(streamed.body, posted.body)
        self.assertEqual(streamed._llm_context_text(), SHOWCASE_MARKDOWN)
        final = [e["message"] for e in events if e.get("type") == "message_update"][-1]
        self.assertEqual(final["llm_markdown"], SHOWCASE_MARKDOWN)
        self.assertEqual(final["body"], streamed.message_format()[0]["body"])


class ShowcaseTourCase(HttpCase):
    def setUp(self):
        super().setUp()
        self.admin = self.env.ref("base.user_admin")
        env = self.env(user=self.admin)
        env["llm.thread"].search([("user_id", "=", self.admin.id)]).unlink()
        self.thread = create_showcase_thread(env)

        provider_class = type(env["llm.provider"])
        dummy_chat = provider_class.dummy_chat

        def slow_chat(self, *args, **kwargs):
            for chunk in dummy_chat(self, *args, **kwargs):
                time.sleep(0.005)
                yield chunk

        self.patch(provider_class, "dummy_chat", slow_chat)


@tagged("post_install", "-at_install")
class TestFormattingShowcaseTour(ShowcaseTourCase):
    def test_formatting_showcase_tour(self):
        self.start_tour("/web", "llm_formatting_showcase_tour", login="admin", timeout=120)


@tagged("post_install", "-at_install")
class TestFormattingShowcaseMobileTour(ShowcaseTourCase):
    browser_size = "390x844"
    touch_enabled = True

    def test_formatting_showcase_mobile_tour(self):
        self.start_tour(
            "/web", "llm_formatting_showcase_mobile_tour", login="admin", timeout=120
        )
