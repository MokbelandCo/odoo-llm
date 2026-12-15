# -*- coding: utf-8 -*-
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "llm_mcp", "mh_1761")
class TestLLMMCPToolPolicy(TransactionCase):
    """Automated tests for MH-1761 ordered MCP tool-name policy rules."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Server = cls.env["llm.mcp.server"]
        cls.Rule = cls.env["llm.mcp.tool.policy.rule"]
        cls.Tool = cls.env["llm.tool"]

        cls.internal_user = cls.env["res.users"].create({
            "name": "Policy Internal User",
            "login": "policy_internal_user",
            "email": "policy_internal@example.com",
            "group_ids": [(6, 0, [cls.env.ref("base.group_user").id])],
        })
        cls.portal_user = cls.env["res.users"].create({
            "name": "Policy Portal User",
            "login": "policy_portal_user",
            "email": "policy_portal@example.com",
            "group_ids": [(6, 0, [cls.env.ref("base.group_portal").id])],
        })
        cls.admin_user = cls.env.ref("base.user_admin")

        cls.server = cls.Server.create({
            "name": "Policy Test Server",
            "transport": "http",
            "url": "https://policy.example.com/mcp",
            "tool_name_prefix": "pol_",
            "auth_scope": "shared",
            "auth_type": "none",
        })

    def _create_mcp_tool(self, remote_name, **extra):
        vals = {
            "name": f"{self.server.tool_name_prefix}{remote_name}",
            "implementation": "mcp",
            "mcp_server_id": self.server.id,
            "mcp_remote_name": remote_name,
            "description": f"Tool {remote_name}",
            "active": True,
            "default": False,
            "always_include": "no",
            **({"portal_ai_safe": False} if "portal_ai_safe" in self.env["llm.tool"]._fields else {}),
        }
        vals.update(extra)
        if "portal_ai_safe" not in self.env["llm.tool"]._fields:
            vals.pop("portal_ai_safe", None)
        return self.Tool.create(vals)

    def test_01_exact_and_regex_matching_remote_and_local(self):
        self.Rule.create([
            {
                "server_id": self.server.id,
                "sequence": 10,
                "name": "Exact remote search",
                "match_type": "exact",
                "match_target": "remote",
                "pattern": "search_kb",
                "set_default": "true",
                "set_always_include": "internal",
                "set_portal_ai_safe": "false",
            },
            {
                "server_id": self.server.id,
                "sequence": 20,
                "name": "Exact local prefixed",
                "match_type": "exact",
                "match_target": "local",
                "pattern": "pol_public_faq",
                "set_default": "false",
                "set_always_include": "always",
                "set_portal_ai_safe": "true",
            },
            {
                "server_id": self.server.id,
                "sequence": 30,
                "name": "Regex remote ticket*",
                "match_type": "regex",
                "match_target": "remote",
                "pattern": r"^ticket_.*$",
                "set_default": "true",
                "set_always_include": "no",
                "set_portal_ai_safe": "false",
            },
        ])

        t_search = self._create_mcp_tool("search_kb")
        t_faq = self._create_mcp_tool("public_faq")
        t_ticket = self._create_mcp_tool("ticket_create")
        t_unmatched = self._create_mcp_tool(
            "other_tool", default=True, always_include="internal", portal_ai_safe=False
        )

        self.server._apply_tool_policy_to_tools(t_search | t_faq | t_ticket | t_unmatched)

        self.assertTrue(t_search.default)
        self.assertEqual(t_search.always_include, "internal")
        if "portal_ai_safe" in self.env["llm.tool"]._fields:
            self.assertFalse(t_search.portal_ai_safe)

        self.assertFalse(t_faq.default)
        self.assertEqual(t_faq.always_include, "always")
        if "portal_ai_safe" in self.env["llm.tool"]._fields:
            self.assertTrue(t_faq.portal_ai_safe)

        self.assertTrue(t_ticket.default)
        self.assertEqual(t_ticket.always_include, "no")
        if "portal_ai_safe" in self.env["llm.tool"]._fields:
            self.assertFalse(t_ticket.portal_ai_safe)

        # No-match leaves existing tool flags completely unchanged
        self.assertTrue(t_unmatched.default)
        self.assertEqual(t_unmatched.always_include, "internal")
        if "portal_ai_safe" in self.env["llm.tool"]._fields:
            self.assertFalse(t_unmatched.portal_ai_safe)

    def test_02_sequence_precedence_id_tiebreak_and_first_match_wins_no_cascade(self):
        # Two rules with identical sequence: lower ID wins
        r_first = self.Rule.create({
            "server_id": self.server.id,
            "sequence": 10,
            "name": "First rule (leave always_include unchanged)",
            "match_type": "regex",
            "match_target": "remote",
            "pattern": r"^alpha_.*",
            "set_default": "true",
            "set_always_include": "unchanged",
            "set_portal_ai_safe": "unchanged",
        })
        r_second = self.Rule.create({
            "server_id": self.server.id,
            "sequence": 10,
            "name": "Second rule (same seq, higher ID)",
            "match_type": "regex",
            "match_target": "remote",
            "pattern": r"^alpha_.*",
            "set_default": "false",
            "set_always_include": "internal",
            "set_portal_ai_safe": "false",
        })
        self.assertLess(r_first.id, r_second.id)

        # Inactive rule with lower sequence must be skipped
        self.Rule.create({
            "server_id": self.server.id,
            "sequence": 1,
            "active": False,
            "name": "Inactive override",
            "match_type": "regex",
            "match_target": "remote",
            "pattern": r".*",
            "set_default": "false",
            "set_always_include": "internal",
        })

        tool = self._create_mcp_tool("alpha_one", default=False, always_include="no")
        self.server._apply_tool_policy_to_tools(tool)

        # First match wins in its entirety: set_default='true' applied,
        # and unchanged does NOT fall through to r_second!
        self.assertTrue(tool.default)
        self.assertEqual(tool.always_include, "no")

    def test_03_explicit_flag_clearing(self):
        self.Rule.create({
            "server_id": self.server.id,
            "sequence": 5,
            "name": "Clear all flags",
            "match_type": "exact",
            "match_target": "remote",
            "pattern": "clear_me",
            "set_default": "false",
            "set_always_include": "no",
            "set_portal_ai_safe": "false",
        })
        tool = self._create_mcp_tool(
            "clear_me", default=True, always_include="always", portal_ai_safe=True
        )
        self.server._apply_tool_policy_to_tools(tool)
        self.assertFalse(tool.default)
        self.assertEqual(tool.always_include, "no")
        if "portal_ai_safe" in self.env["llm.tool"]._fields:
            self.assertFalse(tool.portal_ai_safe)

    def test_04_invalid_regex_rejected(self):
        with self.assertRaises(ValidationError):
            self.Rule.create({
                "server_id": self.server.id,
                "sequence": 10,
                "name": "Bad Regex",
                "match_type": "regex",
                "match_target": "remote",
                "pattern": "[unclosed(",
            })

    def test_05_portal_safety_constraint_enforced(self):
        # Portal-reaching always_include requires set_portal_ai_safe='true'
        for audience in ("portal", "authenticated", "always"):
            with self.assertRaises(ValidationError):
                self.Rule.create({
                    "server_id": self.server.id,
                    "sequence": 10,
                    "name": f"Unsafe {audience}",
                    "match_type": "regex",
                    "match_target": "remote",
                    "pattern": ".*",
                    "set_always_include": audience,
                    "set_portal_ai_safe": "false",
                })
            with self.assertRaises(ValidationError):
                self.Rule.create({
                    "server_id": self.server.id,
                    "sequence": 10,
                    "name": f"Unchanged portal safe {audience}",
                    "match_type": "regex",
                    "match_target": "remote",
                    "pattern": ".*",
                    "set_always_include": audience,
                    "set_portal_ai_safe": "unchanged",
                })

        # Valid when set_portal_ai_safe == 'true'
        rule = self.Rule.create({
            "server_id": self.server.id,
            "sequence": 10,
            "name": "Safe portal rule",
            "match_type": "exact",
            "match_target": "remote",
            "pattern": "safe_tool",
            "set_always_include": "portal",
            "set_portal_ai_safe": "true",
        })
        self.assertEqual(rule.set_always_include, "portal")

    def test_06_sync_lifecycle_initial_refresh_and_idempotency(self):
        self.Rule.create({
            "server_id": self.server.id,
            "sequence": 10,
            "name": "Internal catch-all",
            "match_type": "regex",
            "match_target": "remote",
            "pattern": ".*",
            "set_default": "false",
            "set_always_include": "internal",
            "set_portal_ai_safe": "false",
        })

        initial_catalog = [
            {"name": "tool_a", "description": "Tool A", "inputSchema": {}},
            {"name": "tool_b", "description": "Tool B", "inputSchema": {}},
        ]
        summary1 = self.server._update_tools_with_summary(initial_catalog)
        self.assertEqual(len(summary1["added"]), 2)
        self.assertEqual(len(summary1["updated"]), 0)
        self.assertEqual(len(summary1["removed"]), 0)
        self.assertEqual(len(self.server.tool_ids), 2)
        for t in self.server.tool_ids:
            self.assertEqual(t.always_include, "internal")
            if "portal_ai_safe" in self.env["llm.tool"]._fields:
                self.assertFalse(t.portal_ai_safe)

        # Repeat sync with same catalog is idempotent (no duplicates, no churn)
        summary2 = self.server._update_tools_with_summary(initial_catalog)
        self.assertEqual(len(summary2["added"]), 0)
        self.assertEqual(len(summary2["removed"]), 0)
        self.assertEqual(len(self.server.tool_ids), 2)

        # Refresh with newly added tool_c and removed tool_b
        refreshed_catalog = [
            {"name": "tool_a", "description": "Tool A updated", "inputSchema": {}},
            {"name": "tool_c", "description": "Tool C new", "inputSchema": {}},
        ]
        summary3 = self.server._update_tools_with_summary(refreshed_catalog)
        self.assertEqual(len(summary3["added"]), 1)
        self.assertEqual(len(summary3["updated"]), 1)
        self.assertEqual(len(summary3["removed"]), 1)
        tool_c = self.server.tool_ids.filtered(lambda t: t.mcp_remote_name == "tool_c")
        self.assertEqual(len(tool_c), 1)
        self.assertEqual(tool_c.always_include, "internal")
        if "portal_ai_safe" in self.env["llm.tool"]._fields:
            self.assertFalse(tool_c.portal_ai_safe)

    def test_07_acls_and_ui_view(self):
        rule = self.Rule.with_user(self.admin_user).create({
            "server_id": self.server.id,
            "sequence": 10,
            "name": "Admin Rule",
            "match_type": "exact",
            "match_target": "remote",
            "pattern": "foo",
        })

        # Internal user can read, cannot create/write/unlink
        self.assertEqual(rule.with_user(self.internal_user).name, "Admin Rule")
        with self.assertRaises(AccessError):
            rule.with_user(self.internal_user).write({"name": "Hacked"})
        with self.assertRaises(AccessError):
            self.Rule.with_user(self.internal_user).create({
                "server_id": self.server.id,
                "name": "Unauthorized",
                "pattern": "bar",
            })
        with self.assertRaises(AccessError):
            rule.with_user(self.internal_user).unlink()

        # Portal user has no read access
        with self.assertRaises(AccessError):
            self.Rule.with_user(self.portal_user).search([])

        # Form view compiles cleanly and exposes policy UI
        view = self.Server.get_view(view_type="form")
        self.assertIn("tool_policy_rule_ids", view["arch"])
        self.assertIn("action_apply_tool_policies", view["arch"])
        self.assertIn("llm_instructions", view["arch"])
