from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.llm_thread.models.llm_thread import TITLE_UPDATE_BUS_TYPE


@tagged("post_install", "-at_install", "llm_thread")
class TestRenameThreadTool(TransactionCase):
    """MH-1647: rename_current_thread tool permissions, validation, and bus notifications."""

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
                "name": "Alice Rename Owner",
                "login": "alice_rename_test",
                "email": "alice.rename@example.com",
                "groups_id": [(6, 0, [group_user.id])],
                "company_id": cls.company.id,
                "company_ids": [(6, 0, [cls.company.id])],
            }
        )
        cls.bob = cls.env["res.users"].with_context(no_reset_password=True).create(
            {
                "name": "Bob Other User",
                "login": "bob_rename_test",
                "email": "bob.rename@example.com",
                "groups_id": [(6, 0, [group_user.id])],
                "company_id": cls.company.id,
                "company_ids": [(6, 0, [cls.company.id])],
            }
        )
        cls.portal_user = cls.env["res.users"].with_context(no_reset_password=True).create(
            {
                "name": "Portal Rename User",
                "login": "portal_rename_test",
                "email": "portal.rename@example.com",
                "groups_id": [(6, 0, [group_portal.id])],
                "company_id": cls.company.id,
                "company_ids": [(6, 0, [cls.company.id])],
            }
        )

        services = cls.env["llm.provider"]._selection_service()
        cls.provider = cls.env["llm.provider"].sudo().create(
            {
                "name": "Rename Test Provider",
                "service": services[0][0] if services else "dummy",
            }
        )
        cls.model = cls.env["llm.model"].sudo().create(
            {
                "name": "rename-test-model",
                "provider_id": cls.provider.id,
                "model_use": "chat",
            }
        )
        cls.rename_tool = cls.env["llm.tool"].sudo().search(
            [("name", "=", "rename_current_thread")], limit=1
        )

    def _make_thread(self, user, name="Initial Thread"):
        return self.env["llm.thread"].with_user(user).create(
            {
                "name": name,
                "provider_id": self.provider.id,
                "model_id": self.model.id,
                "user_id": user.id,
                "tool_ids": [(6, 0, self.rename_tool.ids)],
            }
        )

    def _make_tool_message(self, thread):
        return self.env["mail.message"].sudo().create(
            {
                "model": "llm.thread",
                "res_id": thread.id,
                "body": "tool call",
                "subtype_id": self.env.ref("llm.mt_tool").id,
            }
        )

    def _capture_bus(self):
        events = []
        original = self.env["bus.bus"].__class__._sendone

        def spy(bus_self, channel, notification_type, message):
            events.append((channel, notification_type, message))
            return original(bus_self, channel, notification_type, message)

        return events, patch.object(self.env["bus.bus"].__class__, "_sendone", spy)

    def test_rename_tool_registered_and_trims_name_and_notifies_owner(self):
        self.assertTrue(self.rename_tool, "rename_current_thread tool must be registered")
        thread = self._make_thread(self.alice, "Old Title")
        msg = self._make_tool_message(thread)

        events, bus_patch = self._capture_bus()
        with bus_patch:
            result = (
                self.rename_tool.with_user(self.alice)
                .with_context(message=msg)
                .execute({"name": "  Quarterly Planning  "})
            )

        self.assertEqual(result, {"renamed": True, "name": "Quarterly Planning"})
        self.assertEqual(thread.name, "Quarterly Planning")

        title_events = [e for e in events if e[1] == TITLE_UPDATE_BUS_TYPE]
        self.assertEqual(len(title_events), 1)
        channel, _ntype, payload = title_events[0]
        self.assertEqual(channel, self.alice.partner_id)
        self.assertEqual(payload, {"thread_id": thread.id, "name": "Quarterly Planning"})

    def test_title_parameter_preferred_over_name(self):
        thread = self._make_thread(self.alice, "Old Title")
        msg = self._make_tool_message(thread)
        tool = self.rename_tool.with_user(self.alice).with_context(message=msg)

        result = tool.execute({"title": "  From Title  "})
        self.assertEqual(result, {"renamed": True, "name": "From Title"})
        self.assertEqual(thread.name, "From Title")

        result = tool.execute({"name": "From Name", "title": "From Title Wins"})
        self.assertEqual(result, {"renamed": True, "name": "From Title Wins"})
        self.assertEqual(thread.name, "From Title Wins")

        result = tool.execute({"name": "  Fallback Name  ", "title": "   "})
        self.assertEqual(result, {"renamed": True, "name": "Fallback Name"})
        self.assertEqual(thread.name, "Fallback Name")

        with self.assertRaises(UserError):
            tool.execute({"name": "  ", "title": ""})
        self.assertEqual(thread.name, "Fallback Name")

    def test_blank_and_whitespace_names_rejected_without_notification(self):
        thread = self._make_thread(self.alice, "Stable Title")
        msg = self._make_tool_message(thread)

        events, bus_patch = self._capture_bus()
        with bus_patch:
            for bad_name in ("", "   ", "\n\t  "):
                with self.assertRaises(UserError):
                    self.rename_tool.with_user(self.alice).with_context(message=msg).execute(
                        {"name": bad_name}
                    )

        self.assertEqual(thread.name, "Stable Title")
        self.assertFalse([e for e in events if e[1] == TITLE_UPDATE_BUS_TYPE])

    def test_identical_name_produces_no_bus_update(self):
        thread = self._make_thread(self.alice, "Same Name")
        msg = self._make_tool_message(thread)

        events, bus_patch = self._capture_bus()
        with bus_patch:
            result = (
                self.rename_tool.with_user(self.alice)
                .with_context(message=msg)
                .execute({"name": "  Same Name  "})
            )
            thread.with_user(self.alice).write({"name": "Same Name"})

        self.assertEqual(result, {"renamed": False, "name": "Same Name"})
        self.assertFalse([e for e in events if e[1] == TITLE_UPDATE_BUS_TYPE])

    def test_tool_cannot_target_another_thread(self):
        thread_a = self._make_thread(self.alice, "Thread A")
        thread_b = self._make_thread(self.alice, "Thread B")
        msg_a = self._make_tool_message(thread_a)

        # Even if a model supplies thread_id pointing to thread_b, only thread_a is affected
        result = (
            self.rename_tool.with_user(self.alice)
            .with_context(message=msg_a)
            .execute({"name": "Renamed A", "thread_id": thread_b.id})
        )
        self.assertEqual(result["name"], "Renamed A")
        self.assertEqual(thread_a.name, "Renamed A")
        self.assertEqual(thread_b.name, "Thread B")

    def test_headless_unauthorized_and_external_calls_rejected(self):
        thread = self._make_thread(self.alice, "Private Chat")
        msg = self._make_tool_message(thread)

        events, bus_patch = self._capture_bus()
        with bus_patch:
            # 1. Headless call (no message context)
            with self.assertRaises(AccessError):
                self.env["llm.thread.rename.tool"].with_user(self.alice).rename_current_thread(
                    name="Headless"
                )

            # 2. Unauthorized user (Bob does not own Alice's private thread)
            with self.assertRaises(AccessError):
                self.env["llm.thread.rename.tool"].with_user(self.bob).with_context(
                    message=msg
                ).rename_current_thread(name="Bob Hijack")

            # 3. External turn flag blocks rename even for owner
            with self.assertRaises(AccessError):
                self.env["llm.thread.rename.tool"].with_user(self.alice).with_context(
                    message=msg, llm_shared_external_turn=True
                ).rename_current_thread(name="External SMS Rename")

            # 4. Portal user cannot rename
            with self.assertRaises(AccessError):
                self.env["llm.thread.rename.tool"].with_user(self.portal_user).with_context(
                    message=msg
                ).rename_current_thread(name="Portal Rename")

        self.assertEqual(thread.name, "Private Chat")
        self.assertFalse([e for e in events if e[1] == TITLE_UPDATE_BUS_TYPE])

    def test_manual_write_notifies_and_rollback_leaves_no_bus_row(self):
        thread = self._make_thread(self.alice, "Before Manual")

        # Rolled-back savepoint leaves no bus.bus record committed
        bus_before = self.env["bus.bus"].sudo().search_count([])
        try:
            with self.env.cr.savepoint():
                thread.with_user(self.alice).write({"name": "Rolled Back Title"})
                raise RuntimeError("Simulated rollback")
        except RuntimeError:
            pass
        thread.invalidate_recordset(["name"])
        self.assertEqual(thread.name, "Before Manual")
        self.assertEqual(self.env["bus.bus"].sudo().search_count([]), bus_before)

        # Committed manual write emits title update
        events, bus_patch = self._capture_bus()
        with bus_patch:
            thread.with_user(self.alice).write({"name": "After Manual"})
        title_events = [e for e in events if e[1] == TITLE_UPDATE_BUS_TYPE]
        self.assertEqual(len(title_events), 1)
        self.assertEqual(title_events[0][2], {"thread_id": thread.id, "name": "After Manual"})
