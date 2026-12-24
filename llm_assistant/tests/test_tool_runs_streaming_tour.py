import json
import threading
from unittest.mock import patch

from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install")
class TestToolRunsStreamingTour(HttpCase):
    """MH-2047: a real two-round stream only collapses its tools at the end."""

    def test_tool_runs_streaming_tour(self):
        env = self.env(user=self.env.ref("base.user_admin"))
        provider = env["llm.provider"].create(
            {
                "name": "Streaming Tour Provider",
                "service": env["llm.provider"]._selection_service()[0][0],
            }
        )
        model = env["llm.model"].create(
            {"name": "streaming-tour", "provider_id": provider.id, "model_use": "chat"}
        )
        retriever = env.ref("llm_tool.llm_tool_odoo_record_retriever")
        thread = env["llm.thread"].create(
            {
                "name": "Tool Runs Streaming Thread",
                "provider_id": provider.id,
                "model_id": model.id,
                "user_id": env.uid,
                "tool_ids": [(6, 0, retriever.ids)],
            }
        )

        def round_of(*calls):
            return {
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": retriever.name,
                            "arguments": json.dumps({"model": model_name, "limit": 1}),
                        },
                    }
                    for call_id, model_name in calls
                ]
            }

        replies = [
            round_of(("live_1", "res.partner"), ("live_2", "no.such.model")),
            round_of(("live_3", "res.users")),
            {"content": "Both rounds are done."},
        ]
        requests = []

        def chat(model, messages, stream=False, tools=None, **kwargs):
            index = len(requests)
            requests.append(index)
            reply = replies[index]
            if not stream:
                return reply

            def generator():
                if index:
                    # Leave the browser time to show the gap between two rounds.
                    threading.Event().wait(1.5)
                yield reply

            return generator()

        with patch.object(type(env["llm.model"]), "chat", autospec=True, side_effect=chat):
            self.start_tour(
                f"/web#action={env.ref('llm_thread.action_llm_chat').id}"
                f"&active_id=llm.thread_{thread.id}",
                "llm_assistant_tool_runs_streaming_tour",
                login="admin",
            )
        self.assertEqual(len(requests), 3)
