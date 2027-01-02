# -*- coding: utf-8 -*-
import json
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "llm_mcp", "mh_1764")
class TestLLMMCPPluginCoordinator(TransactionCase):
    """Automated tests for MH-1764 plugin instructions, shared OAuth coordinator, and refresh tool."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not cls.registry.in_test_mode():
            cls.registry.enter_test_mode(cls.cr)
            cls.addClassCleanup(cls.registry.leave_test_mode)
        cls.Server = cls.env["llm.mcp.server"]
        cls.Tool = cls.env["llm.tool"]
        cls.Cred = cls.env["llm.mcp.user.credential"]
        cls.ConnReq = cls.env["llm.mcp.connection.request"]
        cls.OAuthState = cls.env["llm.mcp.oauth.state"]

        cls.internal_user = cls.env["res.users"].create({
            "name": "Coord Internal User",
            "login": "coord_internal_user",
            "email": "coord_internal@example.com",
            "groups_id": [(6, 0, [cls.env.ref("base.group_user").id])],
        })
        cls.other_user = cls.env["res.users"].create({
            "name": "Coord Other User",
            "login": "coord_other_user",
            "email": "coord_other@example.com",
            "groups_id": [(6, 0, [cls.env.ref("base.group_user").id])],
        })
        cls.portal_user = cls.env["res.users"].create({
            "name": "Coord Portal User",
            "login": "coord_portal_user",
            "email": "coord_portal@example.com",
            "groups_id": [(6, 0, [cls.env.ref("base.group_portal").id])],
        })

        services = cls.env["llm.provider"]._get_available_services()
        if services:
            cls.provider = cls.env["llm.provider"].create({
                "name": "Coord Dummy Provider",
                "service": services[0][0],
                "api_key": "sk-dummy",
            })
        else:
            with patch.object(
                type(cls.env["llm.provider"]),
                "_get_available_services",
                return_value=[("dummy_test", "Dummy Test")],
            ):
                cls.provider = cls.env["llm.provider"].create({
                    "name": "Coord Dummy Provider",
                    "service": "dummy_test",
                    "api_key": "sk-dummy",
                })
        cls.model = cls.env["llm.model"].create({
            "name": "coord-dummy-model",
            "provider_id": cls.provider.id,
            "model_use": "chat",
        })
        cls.thread = cls.env["llm.thread"].with_user(cls.internal_user).create({
            "name": "Coord Test Thread",
            "provider_id": cls.provider.id,
            "model_id": cls.model.id,
        })

        cls.oauth_server = cls.Server.create({
            "name": "External OAuth Plugin",
            "transport": "http",
            "url": "https://ext-plugin.example.com/mcp",
            "tool_name_prefix": "ext_",
            "auth_scope": "per_user",
            "auth_type": "oauth",
            "oauth_grant_type": "authorization_code",
            "oauth_client_id": "client-id-123",
            "oauth_authorization_endpoint": "https://ext-plugin.example.com/oauth/authorize",
            "oauth_token_endpoint": "https://ext-plugin.example.com/oauth/token",
            "plugin_description": "External docs and ticket plugin.",
            "llm_instructions": "Use ext_ tools to look up external documentation.",
            "is_active": True,
        })
        cls.disabled_server = cls.Server.create({
            "name": "Disabled Plugin",
            "transport": "http",
            "url": "https://disabled.example.com/mcp",
            "auth_scope": "per_user",
            "auth_type": "oauth",
            "oauth_grant_type": "authorization_code",
            "plugin_description": "Should not be advertised.",
            "llm_instructions": "Never show this.",
            "is_active": False,
        })
        cls.private_other_server = cls.Server.create({
            "name": "Other User Private Plugin",
            "transport": "http",
            "url": "https://private-other.example.com/mcp",
            "auth_scope": "per_user",
            "auth_type": "oauth",
            "oauth_grant_type": "authorization_code",
            "owner_user_id": cls.other_user.id,
            "plugin_description": "Private to other user.",
            "llm_instructions": "Secret private instructions.",
            "is_active": True,
        })

        cls.mcp_tool = cls.Tool.create({
            "name": "ext_get_article",
            "implementation": "mcp",
            "mcp_server_id": cls.oauth_server.id,
            "mcp_remote_name": "get_article",
            "description": "Fetch an article",
            "active": True,
            "always_include": "internal",
            "portal_ai_safe": False,
        })

    def _run_tool_call(self, thread, user, tool_call):
        events = list(thread.with_user(user)._execute_tool_call(tool_call, None))
        return events

    def test_01_plugin_instructions_bounded_and_scoped(self):
        msgs = self.thread.with_user(self.internal_user).get_prepend_messages()
        plugin_msgs = [m for m in msgs if "[mcp_plugins]" in (m.get("content") or "")]
        self.assertEqual(len(plugin_msgs), 1)
        body = plugin_msgs[0]["content"]
        self.assertIn("External OAuth Plugin", body)
        self.assertIn("authentication_required", body)
        self.assertIn("Use ext_ tools to look up external documentation.", body)
        # Disabled and other-user-owned plugins must NOT appear
        self.assertNotIn("Disabled Plugin", body)
        self.assertNotIn("Other User Private Plugin", body)
        # No secrets
        self.assertNotIn("client-id-123", body)

        # Portal user must NEVER receive plugin instructions
        portal_thread = self.env["llm.thread"].sudo().create({
            "name": "Portal Thread",
            "provider_id": self.provider.id,
            "model_id": self.model.id,
            "user_id": self.portal_user.id,
        })
        portal_msgs = portal_thread.with_user(self.portal_user).get_prepend_messages()
        self.assertFalse(any("[mcp_plugins]" in (m.get("content") or "") for m in portal_msgs))

    def test_02_direct_tool_call_intercept_connect_and_exactly_once_resume(self):
        tool_call = {
            "id": "call_direct_1",
            "function": {
                "name": "ext_get_article",
                "arguments": '{"article_id": 42}',
            },
        }
        # 1. Direct advertised-tool call without OAuth suspends and emits connection_required
        events = self._run_tool_call(self.thread, self.internal_user, tool_call)
        conn_events = [e for e in events if e.get("type") == "mcp_connection_required"]
        self.assertEqual(len(conn_events), 1)
        payload = conn_events[0]["request"]
        self.assertEqual(payload["client_id"], self.oauth_server.id)
        self.assertTrue(payload["token"])
        self.assertNotIn("client-id-123", str(payload))

        req = self.ConnReq.sudo().search([("token", "=", payload["token"])])
        self.assertEqual(len(req), 1)
        self.assertEqual(req.state, "pending")
        self.assertEqual(req.source, "intercept")

        # 2. User clicks Connect -> launches existing OAuth flow linked to same request
        fake_meta = (
            {"resource": "https://ext-plugin.example.com/mcp"},
            "https://ext-plugin.example.com",
            {
                "issuer": "https://ext-plugin.example.com",
                "authorization_endpoint": "https://ext-plugin.example.com/oauth/authorize",
                "token_endpoint": "https://ext-plugin.example.com/oauth/token",
            },
        )
        with patch.object(
            type(self.oauth_server),
            "_discover_oauth_metadata",
            return_value=fake_meta,
        ):
            connect_info = req.with_user(self.internal_user)._start_user_connect(session={})
        self.assertEqual(connect_info["status"], "redirect")
        self.assertIn("https://ext-plugin.example.com/oauth/authorize", connect_info["url"])
        self.assertEqual(req.state, "authorizing")
        oauth_state = self.OAuthState.sudo().search([("connection_request_id", "=", req.id)])
        self.assertEqual(len(oauth_state), 1)

        # 3. Simulate verified OAuth callback: credential becomes connected, resume runs ONCE
        tok_vals = self.Cred.sudo()._token_vals(
            self.oauth_server, self.internal_user, {"access_token": "tok_valid_abc", "expires_in": 3600}
        )
        tok_vals.update({
            "server_id": self.oauth_server.id,
            "user_id": self.internal_user.id,
            "auth_kind": "oauth",
            "state": "connected",
            "tool_ids": [(6, 0, [self.mcp_tool.id])],
        })
        self.Cred.sudo().create(tok_vals)

        exec_counter = {"count": 0}

        def fake_execute(self_tool, params):
            exec_counter["count"] += 1
            return {"article_id": params.get("article_id"), "title": "KB Article 42"}

        with patch.object(type(self.mcp_tool), "execute", fake_execute):
            resume1 = req.sudo()._complete_from_oauth_callback("connected")
            self.assertEqual(resume1["state"], "resumed")
            self.assertEqual(exec_counter["count"], 1)
            self.assertEqual(req.state, "resumed")
            self.assertIn("KB Article 42", str(req.message_id.body_json))

            # Duplicate callback must NOT re-execute the protected tool!
            resume2 = req.sudo()._complete_from_oauth_callback("connected")
            self.assertEqual(resume2["state"], "resumed")
            self.assertEqual(exec_counter["count"], 1)

    def test_02_resumed_tool_with_unusable_result_is_one_safe_error(self):
        secret = "SYNTHETIC-SECRET-4111"
        tool_call = {
            "id": "call_unusable_1",
            "type": "function",
            "function": {
                "name": self.mcp_tool.name,
                "arguments": '{"article_id": 42}',
            },
        }
        self._run_tool_call(self.thread, self.internal_user, tool_call)
        req = self.ConnReq.sudo().search(
            [("thread_id", "=", self.thread.id), ("state", "=", "pending")]
        )
        req.state = "authorizing"
        values = self.Cred.sudo()._token_vals(
            self.oauth_server,
            self.internal_user,
            {"access_token": "tok_valid_abc", "expires_in": 3600},
        )
        values.update(
            server_id=self.oauth_server.id,
            user_id=self.internal_user.id,
            auth_kind="oauth",
            state="connected",
            tool_ids=[(6, 0, [self.mcp_tool.id])],
        )
        self.Cred.sudo().create(values)
        calls = []

        def mcp_execute(tool, **parameters):
            calls.append(parameters)
            return {"name": secret, "ratio": float("nan")}

        with patch.object(type(self.mcp_tool), "mcp_execute", mcp_execute):
            req._complete_from_oauth_callback("connected")
        self.env.flush_all()
        self.env.invalidate_all()
        data = req.message_id.body_json
        self.assertEqual(len(calls), 1)
        self.assertEqual(data["status"], "error")
        self.assertFalse(data.get("result"))
        self.assertIn("outside Odoo may have completed", data["error"])
        self.assertNotIn(secret, str(data))

    def test_03_denial_does_not_execute_and_prevents_reprompt_loop(self):
        tool_call = {
            "id": "call_deny_1",
            "function": {
                "name": "ext_get_article",
                "arguments": '{"article_id": 99}',
            },
        }
        events = self._run_tool_call(self.thread, self.internal_user, tool_call)
        conn_ev = [e for e in events if e.get("type") == "mcp_connection_required"][0]["request"]
        req = self.ConnReq.sudo().search([("token", "=", conn_ev["token"])])
        req.with_user(self.internal_user)._deny_or_cancel(outcome="denied")
        self.assertEqual(req.state, "denied")

        # Re-attempting in same turn must NOT create a new prompt loop
        events2 = self._run_tool_call(self.thread, self.internal_user, tool_call)
        self.assertFalse(any(e.get("type") == "mcp_connection_required" for e in events2))
        self.assertEqual(events2[0]["message"]["body_json"]["status"], "error")

    def test_04_request_mcp_connection_uses_same_coordinator(self):
        ai_tools = self.env["llm.mcp.ai.tools"].with_user(self.internal_user)
        plugins = ai_tools.list_mcp_plugins()
        plugin_ids = [p["client_id"] for p in plugins["plugins"]]
        self.assertIn(self.oauth_server.id, plugin_ids)
        self.assertNotIn(self.disabled_server.id, plugin_ids)
        self.assertNotIn(self.private_other_server.id, plugin_ids)

        # Call request_mcp_connection through thread harness
        events = self._run_tool_call(
            self.thread,
            self.internal_user,
            {
                "id": "call_req_conn_1",
                "function": {
                    "name": "request_mcp_connection",
                    "arguments": json.dumps({"client_id": self.oauth_server.id, "reason": "Need docs"}),
                },
            },
        )
        conn_events = [e for e in events if e.get("type") == "mcp_connection_required"]
        self.assertEqual(len(conn_events), 1)
        req = self.ConnReq.sudo().search([("token", "=", conn_events[0]["request"]["token"])])
        self.assertEqual(req.source, "tool_request")
        self.assertEqual(req.server_id, self.oauth_server)

        # Portal user cannot call request_mcp_connection
        with self.assertRaises(AccessError):
            self.env["llm.mcp.ai.tools"].with_user(self.portal_user).request_mcp_connection(
                self.oauth_server.id
            )

    def test_05_refresh_mcp_tools_single_client_isolated_and_idempotent(self):
        # Set up policy rule on oauth_server
        self.env["llm.mcp.tool.policy.rule"].create({
            "server_id": self.oauth_server.id,
            "sequence": 10,
            "name": "Always internal",
            "match_type": "regex",
            "match_target": "remote",
            "pattern": ".*",
            "set_always_include": "internal",
            "set_portal_ai_safe": "false",
        })

        # Unauthenticated per-user client returns authentication_required
        unauth_res = self.env["llm.mcp.ai.tools"].with_user(self.internal_user).refresh_mcp_tools(
            self.oauth_server.id
        )
        self.assertEqual(unauth_res["status"], "authentication_required")

        # Connect user credential
        tok_vals = self.Cred.sudo()._token_vals(
            self.oauth_server, self.internal_user, {"access_token": "tok_refresh_xyz", "expires_in": 3600}
        )
        tok_vals.update({
            "server_id": self.oauth_server.id,
            "user_id": self.internal_user.id,
            "auth_kind": "oauth",
            "state": "connected",
        })
        cred = self.Cred.sudo().create(tok_vals)

        fake_tools = [
            {"name": "get_article", "description": "Fetch an article v2", "inputSchema": {}},
            {"name": "search_docs", "description": "Search docs", "inputSchema": {}},
        ]

        class _FakeClient:
            def list_tools(self_c):
                return fake_tools

        with patch.object(
            type(self.oauth_server),
            "_get_http_client",
            return_value=_FakeClient(),
        ):
            r1 = self.env["llm.mcp.ai.tools"].with_user(self.internal_user).refresh_mcp_tools(
                self.oauth_server.id
            )
            self.assertEqual(r1["status"], "ok")
            self.assertEqual(r1["client_id"], self.oauth_server.id)
            self.assertEqual(len(r1["added"]), 1)

            new_tool = self.oauth_server.tool_ids.filtered(
                lambda t: t.mcp_remote_name == "search_docs"
            )
            self.assertEqual(len(new_tool), 1)
            self.assertEqual(new_tool.always_include, "internal")
            self.assertFalse(new_tool.portal_ai_safe)
            self.assertIn(new_tool, cred.tool_ids)

            # Repeat refresh is idempotent
            r2 = self.env["llm.mcp.ai.tools"].with_user(self.internal_user).refresh_mcp_tools(
                self.oauth_server.id
            )
            self.assertEqual(r2["status"], "ok")
            self.assertEqual(len(r2["added"]), 0)

        # Portal user rejected
        with self.assertRaises(AccessError):
            self.env["llm.mcp.ai.tools"].with_user(self.portal_user).refresh_mcp_tools(
                self.oauth_server.id
            )

        # Other user's private server rejected with AccessError
        with self.assertRaises(AccessError):
            self.env["llm.mcp.ai.tools"].with_user(self.internal_user).refresh_mcp_tools(
                self.private_other_server.id
            )
