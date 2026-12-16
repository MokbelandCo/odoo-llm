from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install", "llm_thread")
class TestCompactUIAndToolRowsTour(HttpCase):
    """MH-1780: Overlay message actions, compact paired tool rows, pending approvals, and live rename."""

    def test_compact_ui_overlay_actions_and_tool_rows_tour(self):
        admin = self.env.ref("base.user_admin")
        env = self.env(user=admin)
        services = env["llm.provider"]._selection_service()
        provider = env["llm.provider"].create(
            {
                "name": "Compact UI Tour Provider",
                "service": services[0][0] if services else "dummy",
            }
        )
        model = env["llm.model"].create(
            {
                "name": "gpt-4.1",
                "provider_id": provider.id,
                "model_use": "chat",
            }
        )
        thread = env["llm.thread"].create(
            {
                "name": "test2",
                "provider_id": provider.id,
                "model_id": model.id,
                "user_id": admin.id,
                "tool_ids": [(6, 0, [])],
            }
        )

        # 1. User prompt
        thread.sudo().message_post(
            body="Check if there is a label model and fetch recent records.",
            llm_role="user",
            author_id=admin.partner_id.id,
        )

        # 2. Tool-only assistant request + paired failed tool result (same scenario as before screenshot)
        thread.sudo().message_post(
            body="",
            llm_role="assistant",
            author_id=False,
            body_json={
                "tool_calls": [
                    {
                        "id": "call_4c5w7EQHAosNOvnPZd1QzY7E",
                        "type": "function",
                        "function": {
                            "name": "odoo_record_retriever",
                            "arguments": '{"model": "mh.label", "domain": [], "limit": 5}',
                        },
                    }
                ]
            },
        )
        thread.sudo().message_post(
            body="Executing odoo_record_retriever",
            llm_role="tool",
            author_id=False,
            body_json={
                "type": "tool_execution",
                "tool_call_id": "call_4c5w7EQHAosNOvnPZd1QzY7E",
                "tool_name": "odoo_record_retriever",
                "status": "error",
                "arguments": {"model": "mh.label", "domain": [], "limit": 5},
                "error": "Model 'mh.label' does not exist in registry.",
                "duration_ms": 42,
            },
        )

        # 3. Normal assistant message with long prose (for full-width overlay action measurement)
        thread.sudo().message_post(
            body=(
                'It appears there is no model named "label" or "mh.label" '
                "available directly in mokbelhealth, which likely means labels "
                "are either not a standard feature or may be managed under a "
                "different name or area within the system. If you have a specific "
                "context in mind (such as patient tags or product labels), let me know."
            ),
            llm_role="assistant",
            author_id=False,
        )

        # 4. Assistant message with BOTH visible text AND two same-name parallel tool calls
        #    (matched strictly by tool_call_id) + one long-named pending approval tool call
        thread.sudo().message_post(
            body="Checking partner records and requesting approval for update.",
            llm_role="assistant",
            author_id=False,
            body_json={
                "tool_calls": [
                    {
                        "id": "call_parallel_ok",
                        "type": "function",
                        "function": {
                            "name": "odoo_record_retriever",
                            "arguments": '{"model": "res.partner", "limit": 1}',
                        },
                    },
                    {
                        "id": "call_parallel_err",
                        "type": "function",
                        "function": {
                            "name": "odoo_record_retriever",
                            "arguments": '{"model": "nonexistent.model"}',
                        },
                    },
                    {
                        "id": "call_pending_approval_1",
                        "type": "function",
                        "function": {
                            "name": "extremely_long_tool_name_for_patient_record_updater_verification",
                            "arguments": '{"model": "res.partner", "id": 1}',
                        },
                    },
                ]
            },
        )
        thread.sudo().message_post(
            body="Executing odoo_record_retriever",
            llm_role="tool",
            author_id=False,
            body_json={
                "type": "tool_execution",
                "tool_call_id": "call_parallel_ok",
                "tool_name": "odoo_record_retriever",
                "status": "completed",
                "arguments": {"model": "res.partner", "limit": 1},
                "result": {"count": 1, "records": [{"id": 1, "name": "Demo Partner"}]},
                "duration_ms": 18,
            },
        )
        thread.sudo().message_post(
            body="Executing odoo_record_retriever",
            llm_role="tool",
            author_id=False,
            body_json={
                "type": "tool_execution",
                "tool_call_id": "call_parallel_err",
                "tool_name": "odoo_record_retriever",
                "status": "error",
                "arguments": {"model": "nonexistent.model"},
                "error": "Access denied or model not found.",
            },
        )
        thread.sudo().message_post(
            body="Executing extremely_long_tool_name_for_patient_record_updater_verification",
            llm_role="tool",
            author_id=False,
            body_json={
                "type": "tool_execution",
                "tool_call_id": "call_pending_approval_1",
                "tool_name": "extremely_long_tool_name_for_patient_record_updater_verification",
                "status": "awaiting_approval",
                "approval_id": 99999,
                "arguments": {"model": "res.partner", "id": 1},
            },
        )

        # 5. Orphan tool result message (no matching assistant tool_call request)
        thread.sudo().message_post(
            body="Executing orphan_lookup_tool",
            llm_role="tool",
            author_id=False,
            body_json={
                "type": "tool_execution",
                "tool_call_id": "call_orphan_1",
                "tool_name": "orphan_lookup_tool",
                "status": "completed",
                "arguments": {"q": "test"},
                "result": {"ok": True},
            },
        )

        action = self.env.ref("llm_thread.action_llm_chat")
        url = f"/web#action={action.id}&active_id=llm.thread_{thread.id}"
        self.start_tour(url, "llm_thread_compact_ui_and_tool_rows_tour", login="admin")
