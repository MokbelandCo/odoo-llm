from unittest.mock import patch

from odoo.tests import tagged

from .test_markdown_body import SERVICES_TABLE, MarkdownCommon

CHAT_SERVICES = ("openai", "anthropic", "ollama", "dummy")


@tagged("post_install", "-at_install")
class TestMarkdownProviders(MarkdownCommon):
    """The same text gives the same result whichever provider returned it."""

    def _services(self):
        available = {key for key, _label in self.provider._selection_service()}
        return [service for service in CHAT_SERVICES if service in available]

    def test_identical_text_renders_identically(self):
        services = self._services()
        if not services:
            self.skipTest("No chat provider is installed")
        bodies = set()
        for service in services:
            for size in (1, 7, 40, len(SERVICES_TABLE)):
                self.provider.service = service
                thread = self.thread.copy()

                def chat(provider, *args, chunk=size, **kwargs):
                    for start in range(0, len(SERVICES_TABLE), chunk):
                        yield {"content": SERVICES_TABLE[start : start + chunk]}

                with patch.object(type(self.provider), f"{service}_chat", chat):
                    list(thread.generate(user_message_body="Prices?"))
                answer = thread.message_ids.filtered(
                    lambda m: m.llm_role == "assistant"
                )
                self.assertEqual(len(answer), 1, service)
                self.assertServicesTable(answer.body)
                bodies.add(str(answer.body))
        self.assertEqual(len(bodies), 1)

    def test_models_receive_the_source_not_html(self):
        user = self.thread.message_post(body="Prices?", llm_role="user")
        answer = self.thread.message_post(
            body=SERVICES_TABLE, llm_role="assistant", author_id=False
        )
        for service in self._services():
            self.provider.service = service
            with self.subTest(service=service):
                payload = getattr(self.provider, f"{service}_format_messages")(
                    user | answer
                )
                if isinstance(payload, tuple):
                    payload = payload[0]
                content = payload[-1]["content"]
                if isinstance(content, list):
                    content = "".join(part.get("text", "") for part in content)
                self.assertEqual(content.strip(), SERVICES_TABLE)
