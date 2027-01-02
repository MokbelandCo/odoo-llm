import json
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from markupsafe import Markup

from odoo.tests import tagged

from odoo.addons.llm_tool.decorators import llm_tool

from .common import LLMToolCase
from .synthetic_tools import SECRET, Unsupported, register_tool


@tagged("post_install", "-at_install", "llm_tool", "llm_tool_result")
class TestToolResultContract(LLMToolCase):
    """``llm.tool.execute`` returns plain JSON data or raises (mh-2148)."""

    def setUp(self):
        super().setUp()
        self.returned = None
        test = self

        @llm_tool(read_only_hint=True, destructive_hint=False)
        def synthetic_result_tool(self, patient_id: int = 0) -> dict:
            """Return what the test prepared."""
            return test.returned

        self.tool = register_tool(self, synthetic_result_tool)

    def _execute(self, value):
        self.returned = value
        return self.tool.execute({"patient_id": "7"})

    def _rejected(self, value):
        with self.assertRaises(ValueError) as caught:
            self._execute(value)
        text = str(caught.exception)
        self.assertNotIn(SECRET, text)
        self.assertLessEqual(len(text), 400)
        return text

    def test_native_dates_become_iso_strings(self):
        eastern = timezone(timedelta(hours=-5))
        result = self._execute(
            {
                "dob": date(1980, 2, 29),
                "created": datetime(2026, 1, 15, 14, 30, 5),
                "aware": datetime(2026, 1, 15, 9, 30, tzinfo=eastern),
                "recalls": [{"date": date(2027, 3, 1)}, {"date": False}],
                "pair": (date(2027, 4, 1), None),
            }
        )
        self.assertEqual(
            json.loads(json.dumps(result, allow_nan=False)),
            {
                "dob": "1980-02-29",
                "created": "2026-01-15T14:30:05",
                "aware": "2026-01-15T09:30:00-05:00",
                "recalls": [{"date": "2027-03-01"}, {"date": False}],
                "pair": ["2027-04-01", None],
            },
        )

    def test_json_values_are_preserved_exactly(self):
        value = {
            "null": None,
            "false": False,
            "true": True,
            "zero": 0,
            "float": 0.0,
            "amount": 12.35,
            "empty": "",
            "text": "caf\u00e9 2026-01-15",
            "already_serialized": "2026-01-15 14:30:05",
            "list": [],
            "dict": {},
        }
        result = self._execute(value)
        self.assertEqual(result, value)
        self.assertEqual(
            {key: type(item) for key, item in result.items()},
            {key: type(item) for key, item in value.items()},
        )
        for scalar in (False, 0, "", "text", 1.5, None, []):
            with self.subTest(scalar=scalar):
                returned = self._execute(scalar)
                self.assertEqual(returned, scalar)
                self.assertIs(type(returned), type(scalar))

    def test_text_subclass_becomes_plain_text(self):
        result = self._execute({"html": Markup("<b>x</b>")})
        self.assertEqual(result, {"html": "<b>x</b>"})
        self.assertIs(type(result["html"]), str)

    def test_integer_keys_become_text_like_json(self):
        self.assertEqual(
            self._execute({7: {"due": date(2027, 1, 2)}}),
            {"7": {"due": "2027-01-02"}},
        )
        self._rejected({7: SECRET, "7": SECRET})

    def test_returned_object_is_not_modified(self):
        shared = {"date": date(2027, 1, 2)}
        value = {"first": shared, "second": shared}
        self.assertEqual(
            self._execute(value),
            {"first": {"date": "2027-01-02"}, "second": {"date": "2027-01-02"}},
        )
        self.assertEqual(shared, {"date": date(2027, 1, 2)})

    def test_unsupported_types_are_rejected(self):
        partner = self.env["res.partner"].create({"name": SECRET})
        for value in (
            Unsupported(),
            partner,
            SECRET.encode(),
            Decimal("1.10"),
            {SECRET},
            time(9, 30),
            timedelta(days=1),
            iter([SECRET]),
        ):
            with self.subTest(type=type(value).__name__):
                self._rejected(value)
                text = self._rejected({"rows": [{"ok": 1}, {"value": value}]})
                self.assertIn(type(value).__name__, text)
                self.assertIn("rows[1].value", text)

    def test_unsupported_values_are_rejected(self):
        cycle = {"name": SECRET}
        cycle["self"] = [cycle]
        deep = SECRET
        for _index in range(500):
            deep = [deep]
        for label, value in {
            "nan": float("nan"),
            "infinity": float("inf"),
            "negative infinity": float("-inf"),
            "cycle": cycle,
            "depth": deep,
            "nul character": SECRET + "\x00",
            "lone surrogate": SECRET + "\ud800",
        }.items():
            with self.subTest(label):
                self._rejected({"value": value})

    def test_invalid_mapping_keys_are_rejected(self):
        for key in (None, True, 1.5, date(2027, 1, 2), (SECRET, 1), Unsupported()):
            with self.subTest(type=type(key).__name__):
                self._rejected({"rows": {key: SECRET}})

    def test_error_path_does_not_repeat_data_keys(self):
        text = self._rejected({SECRET: {"value": Unsupported()}})
        self.assertIn("Unsupported", text)

    def test_method_executor_reports_an_unsupported_return_by_type(self):
        executor = self.env.ref("llm_tool.llm_tool_odoo_model_method_executor")
        partner = self.env["res.partner"].create({"name": "Synthetic Executor"})
        Partner = type(partner)
        self._add(
            Partner, "synthetic_date", lambda record: {"on": date(2027, 1, 2)}
        )
        self._add(Partner, "synthetic_object", lambda record: Unsupported())

        def call(method):
            return executor.execute(
                {
                    "model": "res.partner",
                    "method": method,
                    "record_ids": [partner.id],
                }
            )

        self.assertEqual(call("synthetic_date")["result"], {"on": "2027-01-02"})
        omitted = call("synthetic_object")
        self.assertNotIn(SECRET, json.dumps(omitted))
        self.assertIn("executed successfully", omitted["message"])
        self.assertEqual(omitted["result"], {"omitted_type": "Unsupported"})

    def _add(self, owner, name, method):
        setattr(owner, name, method)
        self.addCleanup(delattr, owner, name)
