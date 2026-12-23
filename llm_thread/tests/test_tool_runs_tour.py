from odoo.tests import HttpCase, tagged

from odoo.addons.web.tests.test_js import qunit_error_checker


@tagged("post_install", "-at_install", "llm_thread")
class TestToolRunsTour(HttpCase):
    """MH-2047: finished tool runs collapse into one expandable summary row."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        admin = cls.env.ref("base.user_admin")
        env = cls.env(user=admin)
        provider = env["llm.provider"].create(
            {
                "name": "Tool Runs Provider",
                "service": env["llm.provider"]._selection_service()[0][0],
            }
        )
        model = env["llm.model"].create(
            {"name": "tool-runs-model", "provider_id": provider.id, "model_use": "chat"}
        )
        cls.thread = env["llm.thread"].create(
            {
                "name": "Tool Runs Thread",
                "provider_id": provider.id,
                "model_id": model.id,
                "user_id": admin.id,
                "tool_ids": [(6, 0, [])],
            }
        )

    def _say(self, role, body):
        author = self.env.ref("base.partner_admin").id if role == "user" else False
        self.thread.message_post(body=body, llm_role=role, author_id=author)

    def _request(self, call_ids, body=""):
        self.thread.message_post(
            body=body,
            llm_role="assistant",
            author_id=False,
            body_json={
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "odoo_record_retriever",
                            "arguments": '{"model": "res.partner"}',
                        },
                    }
                    for call_id in call_ids
                ]
            },
        )

    def _result(self, call_id, status="completed", **values):
        if status == "completed":
            values.setdefault("result", {"count": 1})
        elif status == "error":
            values.setdefault("error", f"Synthetic failure of {call_id}")
        self.thread.message_post(
            body="Executing odoo_record_retriever",
            llm_role="tool",
            author_id=False,
            body_json={
                "type": "tool_execution",
                "tool_call_id": call_id,
                "tool_name": "odoo_record_retriever",
                "status": status,
                "arguments": {"model": "res.partner"},
                "duration_ms": 12,
                **values,
            },
        )

    def _seed(self):
        # Two rounds of parallel calls to the same tool, results out of order.
        self._say("user", "Audit the partner records")
        self._request(["run_1", "run_2", "run_3", "run_4"])
        for call_id in ("run_3", "run_1", "run_4"):
            self._result(call_id)
        self._result("run_2", "error")
        self._request(["run_5", "run_6", "run_7", "run_8"])
        for call_id in ("run_5", "run_6", "run_7"):
            self._result(call_id)
        self._result("run_8", "error")
        self._say("assistant", "Audit finished.")

        # Text around the calls, calls that never ran and an orphan result.
        self._say("user", "Now update them")
        self._request(["mix_1"], body="Checking one record first.")
        self._result("mix_1")
        self._say("assistant", "Interim finding.")
        self._request(["mix_2", "mix_3", "mix_4"])
        self._result("mix_2", "declined")
        self._result("mix_3", "cancelled")
        self._result("mix_4", "blocked")
        self._result("mix_orphan")
        self._say("assistant", "Nothing was updated.")

        # The last turn still waits for a decision.
        self._say("user", "Try again")
        self._request(["wait_1", "wait_2"])
        self._result("wait_1")
        self._result("wait_2", "awaiting_approval", approval_id=99999)
        self._say("assistant", "Please approve the update.")

    def test_tool_runs_tour(self):
        self._seed()
        action = self.env.ref("llm_thread.action_llm_chat")
        self.start_tour(
            f"/web#action={action.id}&active_id=llm.thread_{self.thread.id}",
            "llm_thread_tool_runs_tour",
            login="admin",
        )
        statuses = [
            message.body_json["status"]
            for message in self.env["mail.message"].search(
                [
                    ("model", "=", "llm.thread"),
                    ("res_id", "=", self.thread.id),
                    ("llm_role", "=", "tool"),
                ]
            )
        ]
        self.assertEqual(len(statuses), 15)
        self.assertIn("awaiting_approval", statuses, "Display never changes the data")

    def test_qunit(self):
        self.browser_js(
            "/web/tests?filter=llm_thread",
            "",
            "",
            login="admin",
            timeout=600,
            error_checker=qunit_error_checker,
        )
