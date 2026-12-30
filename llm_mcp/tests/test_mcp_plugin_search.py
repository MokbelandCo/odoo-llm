from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install", "llm_mcp", "mh_1794")
class TestMcpPluginSearch(TransactionCase):
    """MH-1794: Search eligible MCP plugins and load detailed instructions on demand."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not cls.registry.in_test_mode():
            cls.registry.enter_test_mode(cls.cr)
            cls.addClassCleanup(cls.registry.leave_test_mode)
        internal_group = cls.env.ref("base.group_user")
        portal_group = cls.env.ref("base.group_portal")
        Users = cls.env["res.users"].with_context(no_reset_password=True)
        cls.user_a = Users.create(
            {
                "name": "MCP Search User A",
                "login": "mh1794_user_a",
                "email": "mh1794.a@example.com",
                "groups_id": [(6, 0, [internal_group.id])],
            }
        )
        cls.user_b = Users.create(
            {
                "name": "MCP Search User B",
                "login": "mh1794_user_b",
                "email": "mh1794.b@example.com",
                "groups_id": [(6, 0, [internal_group.id])],
            }
        )
        cls.portal_user = Users.create(
            {
                "name": "MCP Search Portal",
                "login": "mh1794_portal",
                "email": "mh1794.portal@example.com",
                "groups_id": [(6, 0, [portal_group.id])],
            }
        )
        services = cls.env["llm.provider"]._get_available_services()
        if services:
            service = services[0][0]
        else:
            service = "dummy_test"
            provider_class = type(cls.env["llm.provider"])
            cls.startClassPatcher(patch.object(
                provider_class, "_get_available_services",
                return_value=[(service, "Dummy Test")]))
        cls.provider = cls.env["llm.provider"].create(
            {"name": "MH1794 Provider", "service": service, "active": True}
        )
        cls.model = cls.env["llm.model"].create(
            {
                "name": "mh1794-model",
                "provider_id": cls.provider.id,
                "model_use": "chat",
                "active": True,
            }
        )

        # Create 24 eligible plugins so >20 / >6000 chars triggers truncation
        Server = cls.env["llm.mcp.server"].sudo()
        cls.servers = Server
        for idx in range(1, 25):
            cls.servers |= Server.create(
                {
                    "name": f"Synthetic Plugin {idx:02d}",
                    "transport": "http",
                    "url": f"https://secret-internal-{idx}.example.invalid/mcp",
                    "auth_scope": "per_user",
                    "auth_type": "oauth",
                    "oauth_grant_type": "authorization_code",
                    "tool_name_prefix": f"syn{idx:02d}",
                    "plugin_description": (
                        f"Synthetic plugin {idx:02d} "
                        + ("for optical lab tracking and frame orders " if idx == 24 else "for general workflow ")
                        + ("x" * 180)
                    ),
                    "llm_instructions": f"Detailed usage instructions for Synthetic Plugin {idx:02d}. " + ("y" * 260),
                    "is_active": True,
                }
            )
        cls.target_plugin = cls.servers[-1]  # Plugin 24 (beyond 20-plugin truncation)
        cls.disabled_plugin = Server.create(
            {
                "name": "Disabled Optical Plugin",
                "transport": "http",
                "url": "https://disabled.example.invalid/mcp",
                "auth_scope": "per_user",
                "auth_type": "oauth",
                "oauth_grant_type": "authorization_code",
                "plugin_description": "Disabled optical plugin for testing.",
                "is_active": False,
            }
        )

    def test_truncation_search_beyond_limit_and_on_demand_details(self):
        thread = self.env["llm.thread"].with_user(self.user_a).create(
            {
                "name": "MH1794 Thread",
                "user_id": self.user_a.id,
                "provider_id": self.provider.id,
                "model_id": self.model.id,
            }
        )
        block = thread._mcp_plugin_instructions_block()
        self.assertIn("[mcp_plugins]", block)
        self.assertIn("search_plugins", block)
        self.assertIn("get_plugin_details", block)
        self.assertIn("untrusted metadata", block)
        # Initial prompt stays bounded (<= ~6500 chars) and omits plugin 24 initially
        self.assertLessEqual(len(block), 6600)
        self.assertNotIn("Synthetic Plugin 24", block)
        # Never leaks internal endpoint URLs
        self.assertNotIn("secret-internal-", block)

        # search_plugins finds plugin 24 beyond truncation with pagination
        ai_tools = self.env["llm.mcp.ai.tools"].with_user(self.user_a)
        found = ai_tools.search_plugins(query="optical lab tracking", limit=5, offset=0)
        self.assertEqual(found["total_matches"], 1)
        match = found["plugins"][0]
        self.assertEqual(match["client_id"], self.target_plugin.id)
        self.assertEqual(match["availability"], "disconnected")
        self.assertEqual(match["next_action"], "request_mcp_connection")
        self.assertNotIn("url", match)

        # get_plugin_details returns full instructions and verified vs documented capabilities
        details = ai_tools.get_plugin_details(self.target_plugin.id)
        self.assertEqual(details["client_id"], self.target_plugin.id)
        self.assertEqual(details["verified_capabilities"], [])
        self.assertTrue(details["documented_possibilities"]["untrusted_data"])
        self.assertIn("Detailed usage instructions for Synthetic Plugin 24", details["documented_possibilities"]["llm_instructions"])

        # Pagination over all 24 plugins works cleanly
        page1 = ai_tools.search_plugins(query="Synthetic Plugin", limit=10, offset=0)
        self.assertEqual(len(page1["plugins"]), 10)
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["next_offset"], 10)

        # Portal user is strictly excluded
        with self.assertRaises(AccessError):
            self.env["llm.mcp.ai.tools"].with_user(self.portal_user).search_plugins(query="Synthetic")
        with self.assertRaises(AccessError):
            self.env["llm.mcp.ai.tools"].with_user(self.portal_user).get_plugin_details(self.target_plugin.id)

    def test_selected_plugin_tool_prioritized_in_prompt_instructions(self):
        # Create a tool attached to plugin 24 and select it on the thread
        tool24 = self.env["llm.tool"].sudo().create(
            {
                "name": "syn24_check_lab",
                "title": "Check Optical Lab",
                "description": "Check optical lab order.",
                "implementation": "mcp",
                "mcp_server_id": self.target_plugin.id,
                "active": True,
            }
        )
        thread = self.env["llm.thread"].with_user(self.user_a).create(
            {
                "name": "MH1794 Active Tool Thread",
                "user_id": self.user_a.id,
                "provider_id": self.provider.id,
                "model_id": self.model.id,
                "tool_ids": [(4, tool24.id)],
            }
        )
        block = thread._mcp_plugin_instructions_block()
        # Because syn24_check_lab is selected on the thread, Plugin 24's instructions ARE injected!
        self.assertIn("Synthetic Plugin 24", block)
        self.assertIn("Detailed usage instructions for Synthetic Plugin 24", block)
