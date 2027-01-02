import json
from datetime import date, datetime, timedelta, timezone

from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger

from odoo.addons.llm_tool.decorators import llm_tool
from odoo.addons.llm_tool.tests.synthetic_tools import (
    SECRET,
    Unsupported,
    register_tool,
)


@tagged("post_install", "-at_install", "llm_mcp_server", "llm_tool_result")
class TestMcpToolResultContract(TransactionCase):
    """MCP clients read the same JSON the chat stores (mh-2148)."""

    def setUp(self):
        super().setUp()
        self.calls = 0
        self.returned = None
        test = self

        @llm_tool
        def synthetic_mcp_tool(self, name: str = "Synthetic MCP") -> dict:
            """Create a partner, then return what the test prepared."""
            test.calls += 1
            self.env["res.partner"].create({"name": name})
            return test.returned

        self.tool = register_tool(self, synthetic_mcp_tool)
        self.env["llm.mcp.server.config"].get_active_config().tool_mode = "all"

    def _call(self, returned):
        self.returned = returned
        result = self.env["llm.tool"].execute_mcp_tool(
            {"name": self.tool.name, "arguments": {}}
        )
        self.assertEqual(len(result.content), 1)
        return result.isError, result.content[0].text

    def _created(self):
        return self.env["res.partner"].search_count([("name", "=", "Synthetic MCP")])

    def test_dates_and_falsy_values_are_json(self):
        value = {
            "dob": date(1980, 2, 29),
            "as_of": datetime(2026, 1, 15, 14, 30),
            "aware": datetime(2026, 1, 15, 14, 30, tzinfo=timezone(timedelta(0))),
            "recalls": [{"date": date(2027, 3, 1)}],
            "already_serialized": "2027-03-01",
            "null": None,
            "false": False,
            "zero": 0,
            "name": "Zo\u00eb",
        }
        is_error, text = self._call(value)
        self.assertFalse(is_error, text)
        self.assertEqual(
            json.loads(text),
            {
                "dob": "1980-02-29",
                "as_of": "2026-01-15T14:30:00",
                "aware": "2026-01-15T14:30:00+00:00",
                "recalls": [{"date": "2027-03-01"}],
                "already_serialized": "2027-03-01",
                "null": None,
                "false": False,
                "zero": 0,
                "name": "Zo\u00eb",
            },
        )
        self.assertIn("Zo\u00eb", text)
        self.assertEqual(json.loads(text), self.tool.execute({}))

    def test_top_level_values(self):
        for value, expected in (
            ("plain text", "plain text"),
            ('{"already": "json"}', '{"already": "json"}'),
            (None, ""),
            (False, "false"),
            (0, "0"),
            ([], "[]"),
        ):
            with self.subTest(value=value):
                self.assertEqual(self._call(value), (False, expected))

    @mute_logger("odoo.addons.llm_mcp_server.models.llm_tool")
    def test_unusable_result_is_an_error_without_side_effects(self):
        for value in (Unsupported(), float("nan")):
            with self.subTest(type=type(value).__name__):
                self.calls = 0
                is_error, text = self._call({"name": SECRET, "value": value})
                self.assertTrue(is_error, text)
                self.assertNotIn(SECRET, text)
                self.assertIn("Tool execution failed", text)
                self.assertEqual(self.calls, 1)
                self.assertEqual(self._created(), 0)

    def test_error_log_has_no_result_content(self):
        with self.assertLogs(
            "odoo.addons.llm_mcp_server.models.llm_tool", "WARNING"
        ) as logs:
            self._call({"value": Unsupported()})
        self.assertNotIn(SECRET, "\n".join(logs.output))
