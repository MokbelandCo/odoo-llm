import json
from datetime import date
from unittest.mock import patch

from odoo.tests.common import tagged
from odoo.tools import mute_logger

from odoo.addons.llm_thread.tests.test_tool_selection import ToolSelectionCase
from odoo.addons.llm_tool.decorators import llm_tool
from odoo.addons.llm_tool.tests.synthetic_tools import (
    SECRET,
    Unsupported,
    register_tool,
    tool_call,
)


@tagged("post_install", "-at_install", "llm_assistant", "llm_tool_result")
class TestToolResultChat(ToolSelectionCase):
    """A chat turn survives native dates and unusable tool results (mh-2148)."""

    def setUp(self):
        super().setUp()
        self.calls = 0
        self.returned = None
        test = self

        @llm_tool(read_only_hint=True, destructive_hint=False)
        def synthetic_chat_tool(self) -> dict:
            """Return what the test prepared."""
            test.calls += 1
            return test.returned

        self.tool = register_tool(self, synthetic_chat_tool)

    def _chat(self, returned, stream):
        """Run one turn; return the tool messages and what the model read."""
        self.returned = returned
        self.calls = 0
        thread = self._thread(tool_ids=[(6, 0, self.tool.ids)])
        seen = []

        def chat(model, messages, stream=False, **kwargs):
            seen.append(
                [
                    message.body_json
                    for message in messages
                    if message.llm_role == "tool"
                ]
            )
            if len(seen) == 1:
                reply = {"tool_calls": [tool_call(self.tool.name)]}
            else:
                reply = {"content": "Synthetic final answer"}
            return iter([reply]) if stream else reply

        Model = type(self.env["llm.model"])
        with patch.object(Model, "chat", chat), patch.object(
            Model, "supports_streaming", stream, create=True
        ), patch.object(type(self.env.cr), "commit", lambda cr: None):
            events = list(thread.generate(user_message_body="How much is due?"))
        self.env.flush_all()
        self.env.invalidate_all()
        tool_messages = thread.message_ids.filtered(lambda m: m.llm_role == "tool")
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(len(seen), 2, "the model answers after the tool")
        self.assertIn(
            "Synthetic final answer", "".join(thread.message_ids.mapped("body"))
        )
        self.assertFalse([e for e in events if e["type"] == "error"])
        return tool_messages.body_json, seen[1][-1]

    def test_dates_reach_the_model_as_iso(self):
        for stream in (True, False):
            with self.subTest(stream=stream):
                stored, read = self._chat(
                    {"balance_due": 125.5, "next_recall": date(2027, 3, 1)}, stream
                )
                self.assertEqual(stored["status"], "completed")
                self.assertEqual(
                    stored["result"],
                    {"balance_due": 125.5, "next_recall": "2027-03-01"},
                )
                self.assertEqual(read["result"], stored["result"])

    @mute_logger(
        "odoo.addons.llm_tool.models.mail_message",
        "odoo.addons.llm_assistant.models.llm_thread",
    )
    def test_unusable_result_is_one_tool_error(self):
        for stream in (True, False):
            with self.subTest(stream=stream):
                stored, read = self._chat({"value": Unsupported()}, stream)
                self.assertEqual(stored["status"], "error")
                self.assertNotIn("result", stored)
                self.assertNotIn(SECRET, json.dumps(stored))
                self.assertEqual(read["error"], stored["error"])
