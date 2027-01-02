import json
from datetime import date, datetime
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests.common import tagged
from odoo.tools import mute_logger

from odoo.addons.llm_tool.decorators import llm_tool
from odoo.addons.llm_tool.tests.synthetic_tools import (
    SECRET,
    Unsupported,
    register_tool,
    tool_call,
)

from .test_tool_selection import ToolSelectionCase

TOOL_LOGGER = "odoo.addons.llm_tool.models.mail_message"


@tagged("post_install", "-at_install", "llm_thread", "llm_tool_result")
class TestToolResultPersistence(ToolSelectionCase):
    """Tool messages store JSON results and safe failures (mh-2148)."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self.returned = None
        test = self

        @llm_tool(read_only_hint=True, destructive_hint=False)
        def synthetic_read_tool(self, patient_id: int) -> dict:
            """Return what the test prepared."""
            test.calls.append(patient_id)
            if isinstance(test.returned, Exception):
                raise test.returned
            return test.returned

        @llm_tool
        def synthetic_write_tool(self, name: str) -> dict:
            """Create a partner, then return what the test prepared."""
            test.calls.append(name)
            self.env["res.partner"].create({"name": name})
            return test.returned

        self.read_tool = register_tool(self, synthetic_read_tool)
        self.write_tool = register_tool(self, synthetic_write_tool)
        self.thread = self._thread(
            tool_ids=[(6, 0, (self.read_tool | self.write_tool).ids)]
        )

    def _run(self, tool, returned, **arguments):
        self.returned = returned
        message = self.env["mail.message"].post_tool_call(
            tool_call(tool.name, json.dumps(arguments)), thread_model=self.thread
        )
        events = list(message.execute_tool_call(thread_model=self.thread))
        self.env.flush_all()
        self.env.invalidate_all()
        return message, events

    def _read(self, returned):
        return self._run(self.read_tool, returned, patient_id="7")

    def _write(self, returned):
        return self._run(self.write_tool, returned, name="Synthetic Written")

    def _written(self):
        return self.env["res.partner"].search_count(
            [("name", "=", "Synthetic Written")]
        )

    def _event(self, events, kind):
        found = [event for event in events if event["type"] == kind]
        self.assertEqual(len(found), 1, kind)
        return found[0]["tool_data"]

    def _assert_failed(self, message, events):
        """One terminal failure, stored without the rejected result."""
        kinds = [event["type"] for event in events]
        self.assertEqual(
            kinds, ["tool_called", "message_update", "tool_failed", "message_update"]
        )
        data = message.body_json
        self.assertEqual(data["status"], "error")
        self.assertNotIn("result", data)
        self.assertEqual(data["tool_call_id"], "call_synthetic")
        self.assertTrue(data["arguments"])
        event = self._event(events, "tool_failed")
        self.assertEqual(event["status"], "error")
        self.assertEqual(event["error"], data["error"])
        self.assertNotIn(SECRET, json.dumps([data, event], allow_nan=False))
        return data

    def test_nested_dates_are_stored_and_emitted_as_iso(self):
        message, events = self._read(
            {
                "dob": date(1980, 2, 29),
                "recalls": [{"date": date(2027, 3, 1)}, {"date": date(2027, 9, 1)}],
                "as_of": datetime(2026, 1, 15, 14, 30),
                "balance_due": 0,
                "expiry": False,
            }
        )
        expected = {
            "dob": "1980-02-29",
            "recalls": [{"date": "2027-03-01"}, {"date": "2027-09-01"}],
            "as_of": "2026-01-15T14:30:00",
            "balance_due": 0,
            "expiry": False,
        }
        self.assertEqual(self.calls, [7])
        self.assertEqual(message.body_json["status"], "completed")
        self.assertEqual(message.body_json["result"], expected)
        event = self._event(events, "tool_succeeded")
        self.assertEqual(json.loads(json.dumps(event))["result"], expected)
        for name in ("openai", "anthropic", "ollama"):
            formatter = getattr(message, f"{name}_format_message", None)
            if formatter:
                with self.subTest(provider=name):
                    self.assertIn("1980-02-29", json.dumps(formatter()))

    @mute_logger(TOOL_LOGGER)
    def test_unsupported_read_result_is_one_stored_failure(self):
        message, events = self._read({"rows": [{"value": Unsupported()}]})
        data = self._assert_failed(message, events)
        self.assertIn("Unsupported", data["error"])
        self.assertNotIn("execution_state", data)
        self.assertEqual(self.calls, [7])

    @mute_logger(TOOL_LOGGER, "odoo.sql_db")
    def test_value_only_postgres_rejects_is_one_stored_failure(self):
        for returned in (
            {"ratio": float("nan"), "name": SECRET},
            {"text": SECRET + "\x00"},
        ):
            with self.subTest(keys=list(returned)):
                message, events = self._read(returned)
                self._assert_failed(message, events)

    @mute_logger(TOOL_LOGGER)
    def test_failed_write_tool_is_rolled_back_and_not_repeated(self):
        message, events = self._write({"value": Unsupported()})
        data = self._assert_failed(message, events)
        self.assertEqual(self.calls, ["Synthetic Written"])
        self.assertEqual(self._written(), 0)
        self.assertEqual(data["execution_state"], "unknown_execution")
        self.assertIn("rolled back", data["error"])

    def test_successful_write_tool_is_kept(self):
        message, _events = self._write({"on": date(2027, 1, 2)})
        self.assertEqual(message.body_json["result"], {"on": "2027-01-02"})
        self.assertEqual(self._written(), 1)

    @mute_logger(TOOL_LOGGER)
    def test_postprocessing_failure_drops_the_result(self):
        def postprocess(message, tool_data, thread_model=None):
            tool_data["result"]["injected"] = Unsupported()
            raise UserError("Postprocessing stopped")

        with patch.object(
            type(self.env["mail.message"]), "_postprocess_tool_data", postprocess
        ):
            message, events = self._write({"name": SECRET})
        data = self._assert_failed(message, events)
        self.assertEqual(data["execution_state"], "unknown_execution")
        self.assertEqual(self._written(), 0)

    @mute_logger(TOOL_LOGGER)
    def test_postprocessing_output_is_checked_too(self):
        original = type(self.env["mail.message"])._postprocess_tool_data

        def postprocess(message, tool_data, thread_model=None):
            data = original(message, tool_data, thread_model)
            return {**data, "synthetic_metadata": {"on": self.extra}}

        with patch.object(
            type(self.env["mail.message"]), "_postprocess_tool_data", postprocess
        ):
            self.extra = date(2027, 1, 2)
            message, _events = self._read({"ok": True})
            self.assertEqual(
                message.body_json["synthetic_metadata"], {"on": "2027-01-02"}
            )
            self.extra = Unsupported()
            message, events = self._read({"ok": True})
        data = self._assert_failed(message, events)
        self.assertNotIn("synthetic_metadata", data)

    @mute_logger(TOOL_LOGGER)
    def test_persistence_failure_text_is_not_stored(self):
        Message = type(self.env["mail.message"])
        original = Message.write

        def write(messages, vals):
            if (vals.get("body_json") or {}).get("status") == "completed":
                raise ValueError(f"CONTEXT: JSON data: {SECRET}")
            return original(messages, vals)

        with patch.object(Message, "write", write):
            message, events = self._write({"name": SECRET})
        data = self._assert_failed(message, events)
        self.assertEqual(data["execution_state"], "unknown_execution")
        self.assertEqual(self._written(), 0)

    @mute_logger(TOOL_LOGGER)
    def test_tool_error_keeps_its_own_message(self):
        message, events = self._read(UserError("The patient was not found."))
        data = self._assert_failed(message, events)
        self.assertEqual(data["error"], "The patient was not found.")
        self.assertNotIn("execution_state", data)

    @mute_logger(TOOL_LOGGER)
    def test_tool_error_text_is_always_storable(self):
        message, events = self._read(UserError("Bad \x00 text \ud800" + "x" * 50000))
        data = self._assert_failed(message, events)
        self.assertLess(len(data["error"]), 5000)
