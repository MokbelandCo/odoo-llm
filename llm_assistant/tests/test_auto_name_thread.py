from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.llm_thread.models.llm_thread import (
    AUTO_NAME_SYSTEM_INSTRUCTION,
    AUTO_NAME_TOOL_NAME,
    TITLE_UPDATE_BUS_TYPE,
)


@tagged("post_install", "-at_install", "llm_assistant", "llm_thread")
class TestAutoNameThread(TransactionCase):
    """MH-1780: Automatic first-prompt thread naming using rename_current_thread."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not cls.registry.in_test_mode():
            cls.registry.enter_test_mode(cls.cr)
            cls.addClassCleanup(cls.registry.leave_test_mode)
        cls.company = cls.env.company
        group_user = cls.env.ref("base.group_user")
        group_portal = cls.env.ref("base.group_portal")

        cls.alice = cls.env["res.users"].with_context(no_reset_password=True).create(
            {
                "name": "Alice AutoName",
                "login": "alice_autoname_test",
                "email": "alice.autoname@example.com",
                "groups_id": [(6, 0, [group_user.id])],
                "company_id": cls.company.id,
                "company_ids": [(6, 0, [cls.company.id])],
            }
        )
        cls.portal_user = (
            cls.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Portal AutoName",
                    "login": "portal_autoname_test",
                    "email": "portal.autoname@example.com",
                    "groups_id": [(6, 0, [group_portal.id])],
                    "company_id": cls.company.id,
                    "company_ids": [(6, 0, [cls.company.id])],
                }
            )
        )

        services = cls.env["llm.provider"]._selection_service()
        cls.provider = cls.env["llm.provider"].sudo().create(
            {
                "name": "AutoName Test Provider",
                "service": services[0][0] if services else "dummy",
            }
        )
        cls.model = cls.env["llm.model"].sudo().create(
            {
                "name": "autoname-test-model",
                "provider_id": cls.provider.id,
                "model_use": "chat",
            }
        )
        cls.rename_tool = cls.env["llm.tool"].sudo().search(
            [("name", "=", AUTO_NAME_TOOL_NAME)], limit=1
        )

    def _make_thread(self, user, **extra):
        vals = {
            "provider_id": self.provider.id,
            "model_id": self.model.id,
            "user_id": user.id,
            "tool_ids": [(6, 0, [])],
        }
        vals.update(extra)
        return self.env["llm.thread"].with_user(user).create(vals)

    def _capture_bus(self):
        events = []
        original = self.env["bus.bus"].__class__._sendone

        def spy(bus_self, channel, notification_type, message):
            events.append((channel, notification_type, message))
            return original(bus_self, channel, notification_type, message)

        return events, patch.object(self.env["bus.bus"].__class__, "_sendone", spy)

    def _mock_chat(self, responses):
        """Patch llm.model.chat to record calls and return scripted responses."""
        calls = []
        queue = list(responses)

        def fake_chat(model_self, messages, stream=False, tools=None, prepend_messages=None, **kw):
            calls.append(
                {
                    "messages": messages,
                    "tools": tools,
                    "prepend_messages": list(prepend_messages or []),
                }
            )
            nxt = queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            if stream:
                return iter(nxt)
            return nxt

        return calls, patch.object(self.env["llm.model"].__class__, "chat", fake_chat)

    def test_first_prompt_auto_names_unnamed_thread_and_notifies(self):
        thread = self._make_thread(self.alice)
        self.assertTrue(thread.auto_name_pending)
        self.assertTrue(thread.name.startswith("New Chat #"))

        calls, chat_patch = self._mock_chat(
            [
                [
                    {
                        "tool_calls": [
                            {
                                "id": "call_rename_1",
                                "type": "function",
                                "function": {
                                    "name": AUTO_NAME_TOOL_NAME,
                                    "arguments": '{"name": "Monthly Invoice Summary"}',
                                },
                            }
                        ]
                    }
                ],
                [{"content": "Here is your monthly invoice summary."}],
            ]
        )
        bus_events, bus_patch = self._capture_bus()

        with chat_patch, bus_patch, patch.object(self.env.cr, "commit", lambda: None):
            stream_events = list(
                thread.with_user(self.alice).generate(
                    user_message_body="Can you summarize our monthly invoices?"
                )
            )

        self.assertEqual(len(calls), 2)
        # First call included rename_current_thread tool and auto-name instruction
        first_tool_names = calls[0]["tools"].mapped("name")
        self.assertIn(AUTO_NAME_TOOL_NAME, first_tool_names)
        first_system = "\n".join(
            str(m.get("content", ""))
            for m in calls[0]["prepend_messages"]
            if m.get("role") == "system"
        )
        self.assertIn(AUTO_NAME_SYSTEM_INSTRUCTION, first_system)
        self.assertIn("patient identifiers", first_system)

        # Second call (after rename completed) did NOT re-inject auto-name instruction
        second_system = "\n".join(
            str(m.get("content", ""))
            for m in calls[1]["prepend_messages"]
            if m.get("role") == "system"
        )
        self.assertNotIn(AUTO_NAME_SYSTEM_INSTRUCTION, second_system)

        # Thread was renamed and auto_name_pending cleared
        self.assertEqual(thread.name, "Monthly Invoice Summary")
        self.assertFalse(thread.auto_name_pending)

        # Both bus.bus and SSE stream emitted title update
        title_bus = [e for e in bus_events if e[1] == TITLE_UPDATE_BUS_TYPE]
        self.assertEqual(len(title_bus), 1)
        self.assertEqual(
            title_bus[0][2], {"thread_id": thread.id, "name": "Monthly Invoice Summary"}
        )
        sse_titles = [e for e in stream_events if e.get("type") == "thread_title_updated"]
        self.assertEqual(len(sse_titles), 1)
        self.assertEqual(sse_titles[0]["name"], "Monthly Invoice Summary")

    def test_explicitly_named_thread_is_not_auto_renamed(self):
        thread = self._make_thread(self.alice, name="My Custom Title")
        self.assertFalse(thread.auto_name_pending)

        calls, chat_patch = self._mock_chat(
            [[{"content": "Normal reply without auto-rename."}]]
        )
        with chat_patch, patch.object(self.env.cr, "commit", lambda: None):
            list(
                thread.with_user(self.alice).generate(
                    user_message_body="What is our sales total this week?"
                )
            )

        self.assertEqual(len(calls), 1)
        self.assertNotIn(AUTO_NAME_TOOL_NAME, calls[0]["tools"].mapped("name"))
        system_text = "\n".join(
            str(m.get("content", ""))
            for m in calls[0]["prepend_messages"]
            if m.get("role") == "system"
        )
        self.assertNotIn(AUTO_NAME_SYSTEM_INSTRUCTION, system_text)
        self.assertEqual(thread.name, "My Custom Title")

    def test_subsequent_turns_are_not_auto_renamed(self):
        thread = self._make_thread(self.alice)
        calls, chat_patch = self._mock_chat(
            [
                [{"content": "First answer without calling rename."}],
                [{"content": "Second answer."}],
            ]
        )
        with chat_patch, patch.object(self.env.cr, "commit", lambda: None):
            list(thread.with_user(self.alice).generate(user_message_body="First question about stock"))
            self.assertFalse(thread.auto_name_pending)
            list(thread.with_user(self.alice).generate(user_message_body="Second follow-up question"))

        self.assertEqual(len(calls), 2)
        first_system = "\n".join(
            str(m.get("content", "")) for m in calls[0]["prepend_messages"]
        )
        second_system = "\n".join(
            str(m.get("content", "")) for m in calls[1]["prepend_messages"]
        )
        self.assertIn(AUTO_NAME_SYSTEM_INSTRUCTION, first_system)
        self.assertNotIn(AUTO_NAME_SYSTEM_INSTRUCTION, second_system)

    def test_non_substantive_prompt_and_external_turn_not_auto_named(self):
        thread_punct = self._make_thread(self.alice)
        calls, chat_patch = self._mock_chat([[{"content": "Please clarify."}]])
        with chat_patch, patch.object(self.env.cr, "commit", lambda: None):
            list(thread_punct.with_user(self.alice).generate(user_message_body="   ...  "))
        self.assertNotIn(AUTO_NAME_TOOL_NAME, calls[0]["tools"].mapped("name"))

        thread_ext = self._make_thread(self.alice)
        thread_ext.message_post(
            body="External SMS question about hours",
            llm_role="user",
            author_id=self.alice.partner_id.id,
        )
        self.assertFalse(
            thread_ext.with_user(self.alice)
            .with_context(llm_shared_external_turn=True)
            ._can_auto_name_thread()
        )
        self.assertFalse(thread_ext.with_user(self.portal_user)._can_auto_name_thread())

    def test_manual_rename_race_is_not_overwritten(self):
        thread = self._make_thread(self.alice)
        initial_title = thread.name
        msg = self.env["mail.message"].sudo().create(
            {
                "model": "llm.thread",
                "res_id": thread.id,
                "body": "tool call",
                "subtype_id": self.env.ref("llm.mt_tool").id,
            }
        )
        # User manually renames the thread while first turn is in flight
        thread.with_user(self.alice).write({"name": "User Chosen Name"})
        self.assertFalse(thread.auto_name_pending)

        result = (
            self.rename_tool.with_user(self.alice)
            .with_context(
                message=msg,
                llm_auto_name_turn=True,
                llm_auto_name_initial_title=initial_title,
            )
            .execute({"name": "LLM Suggested Name"})
        )
        self.assertEqual(result, {"renamed": False, "name": "User Chosen Name"})
        self.assertEqual(thread.name, "User Chosen Name")

    def test_naming_failure_does_not_block_ordinary_response(self):
        thread = self._make_thread(self.alice)
        original_title = thread.name
        calls, chat_patch = self._mock_chat(
            [
                [
                    {
                        "tool_calls": [
                            {
                                "id": "call_bad_rename",
                                "type": "function",
                                "function": {
                                    "name": AUTO_NAME_TOOL_NAME,
                                    "arguments": '{"name": "   "}',
                                },
                            }
                        ]
                    }
                ],
                [{"content": "Here is your answer despite rename failure."}],
            ]
        )
        with chat_patch, patch.object(self.env.cr, "commit", lambda: None):
            events = list(
                thread.with_user(self.alice).generate(
                    user_message_body="Explain inventory valuation"
                )
            )

        self.assertEqual(thread.name, original_title)
        self.assertFalse(thread.auto_name_pending)
        assistant_bodies = [
            e["message"].get("body", "")
            for e in events
            if e.get("type") in ("message_create", "message_update")
            and e.get("message", {}).get("llm_role") == "assistant"
        ]
        self.assertTrue(
            any("Here is your answer despite rename failure." in b for b in assistant_bodies)
        )

    def test_retry_after_provider_error_still_eligible_for_auto_name(self):
        thread = self._make_thread(self.alice)
        calls, chat_patch = self._mock_chat(
            [
                RuntimeError("Transient upstream 503"),
                [{"content": "Recovered response."}],
            ]
        )
        with chat_patch, patch.object(self.env.cr, "commit", lambda: None):
            # First attempt fails with provider error
            list(
                thread.with_user(self.alice).generate(
                    user_message_body="Check open purchase orders"
                )
            )
            # Still eligible for auto-name on retry because no assistant response succeeded
            self.assertTrue(thread.auto_name_pending)
            self.assertTrue(thread.with_user(self.alice)._can_auto_name_thread())
            # Retry after provider error by re-sending the prompt
            list(
                thread.with_user(self.alice).generate(
                    user_message_body="Check open purchase orders"
                )
            )

        self.assertEqual(len(calls), 2)
        retry_system = "\n".join(
            str(m.get("content", "")) for m in calls[1]["prepend_messages"]
        )
        self.assertIn(AUTO_NAME_SYSTEM_INSTRUCTION, retry_system)
        self.assertFalse(thread.auto_name_pending)
