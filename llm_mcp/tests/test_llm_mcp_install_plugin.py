# -*- coding: utf-8 -*-
import json
import socket
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.llm_mcp.models.llm_mcp_ssrf import validate_mcp_server_url


def _mock_public_dns(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))]


def _mock_private_dns(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port or 443))]


@tagged("post_install", "-at_install", "llm_mcp", "mh_1765")
class TestLLMMCPInstallPlugin(TransactionCase):
    """Automated tests for MH-1765 secure model-callable MCP plugin installation."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not cls.registry.in_test_mode():
            cls.registry.enter_test_mode(cls.cr)
            cls.addClassCleanup(cls.registry.leave_test_mode)
        cls.Server = cls.env["llm.mcp.server"]
        cls.InstallReq = cls.env["llm.mcp.install.request"]
        cls.AITools = cls.env["llm.mcp.ai.tools"]

        cls.internal_user = cls.env["res.users"].create({
            "name": "Install Internal User",
            "login": "install_internal_user",
            "email": "install_internal@example.com",
            "groups_id": [(6, 0, [cls.env.ref("base.group_user").id])],
        })
        cls.portal_user = cls.env["res.users"].create({
            "name": "Install Portal User",
            "login": "install_portal_user",
            "email": "install_portal@example.com",
            "groups_id": [(6, 0, [cls.env.ref("base.group_portal").id])],
        })
        cls.admin_user = cls.env.ref("base.user_admin")

        services = cls.env["llm.provider"]._get_available_services()
        if services:
            cls.provider = cls.env["llm.provider"].create({
                "name": "Install Dummy Provider",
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
                    "name": "Install Dummy Provider",
                    "service": "dummy_test",
                    "api_key": "sk-dummy",
                })
        cls.model = cls.env["llm.model"].create({
            "name": "install-dummy-model",
            "provider_id": cls.provider.id,
            "model_use": "chat",
        })
        cls.internal_thread = cls.env["llm.thread"].with_user(cls.internal_user).create({
            "name": "Install Internal Thread",
            "provider_id": cls.provider.id,
            "model_id": cls.model.id,
        })
        cls.admin_thread = cls.env["llm.thread"].with_user(cls.admin_user).create({
            "name": "Install Admin Thread",
            "provider_id": cls.provider.id,
            "model_id": cls.model.id,
        })

    _call_seq = 0

    def _call_install(self, thread, user, **kwargs):
        type(self)._call_seq += 1
        events = list(
            thread.with_user(user)._execute_tool_call(
                {
                    "id": f"call_install_{type(self)._call_seq}",
                    "function": {
                        "name": "install_mcp_plugin",
                        "arguments": json.dumps(kwargs),
                    },
                },
                None,
            )
        )
        for ev in events:
            if ev.get("type") == "mcp_install_confirmation_required":
                return {"status": "confirmation_required", **ev["request"]}
        body_json = events[0]["message"]["body_json"]
        return body_json

    def test_01_ssrf_url_validation(self):
        # HTTPS public host allowed
        with patch("socket.getaddrinfo", _mock_public_dns):
            canonical = validate_mcp_server_url(self.env, "https://mcp.example.com/v1/mcp")
            self.assertEqual(canonical, "https://mcp.example.com/v1/mcp")

        # HTTP rejected by default
        with self.assertRaises(ValidationError):
            validate_mcp_server_url(self.env, "http://mcp.example.com/mcp")

        # file:// rejected
        with self.assertRaises(ValidationError):
            validate_mcp_server_url(self.env, "file:///etc/passwd")

        # Embedded credentials rejected
        with self.assertRaises(ValidationError):
            validate_mcp_server_url(self.env, "https://user:secret@mcp.example.com/mcp")

        # Direct private / loopback / metadata IPs rejected
        for bad_url in (
            "https://127.0.0.1/mcp",
            "https://10.0.0.5/mcp",
            "https://192.168.1.10/mcp",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/mcp",
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad_url}"):
                validate_mcp_server_url(self.env, bad_url)

        # DNS rebinding / resolving to cloud metadata IP rejected
        with patch("socket.getaddrinfo", _mock_private_dns):
            with self.assertRaises(ValidationError):
                validate_mcp_server_url(self.env, "https://evil-metadata.example.com/mcp")

    def test_02_propose_confirm_and_decline_install_flow(self):
        with patch("socket.getaddrinfo", _mock_public_dns):
            # Calling install_mcp_plugin directly outside a chat thread is refused
            with self.assertRaises(UserError):
                self.AITools.with_user(self.internal_user).install_mcp_plugin(
                    name="No Chat Confirm",
                    url="https://no-chat.example.com/mcp",
                )

            # Propose valid per-user OAuth plugin in chat -> pending request, NOT a server
            res = self._call_install(
                self.internal_thread,
                self.internal_user,
                name="Acme Knowledge MCP",
                url="https://acme-mcp.example.com/mcp",
                transport="http",
                auth_type="oauth",
                auth_scope="per_user",
                tool_name_prefix="acme_",
                plugin_description="Acme documentation plugin.",
                llm_instructions="Use acme_ tools for Acme docs.",
            )
            self.assertEqual(res["status"], "confirmation_required")
            self.assertTrue(res["token"])
            self.assertFalse(
                self.Server.sudo().search([("url", "=", "https://acme-mcp.example.com/mcp")])
            )

            # Confirm by the same user -> creates server via shared service
            req = self.InstallReq.sudo().search([("token", "=", res["token"])])
            confirm_res = req.with_user(self.internal_user)._confirm_install()
            self.assertEqual(confirm_res["status"], "confirmed")
            self.assertEqual(req.state, "confirmed")

            server = self.Server.sudo().browse(confirm_res["result"]["client_id"])
            self.assertTrue(server.exists())
            self.assertEqual(server.owner_user_id, self.internal_user)
            self.assertEqual(server.auth_scope, "per_user")
            self.assertEqual(server.llm_instructions, "Use acme_ tools for Acme docs.")

            # Proposing duplicate URL is rejected without side effects
            dup_res = self._call_install(
                self.internal_thread,
                self.internal_user,
                name="Acme Duplicate",
                url="https://acme-mcp.example.com/mcp",
                transport="http",
                auth_type="oauth",
                auth_scope="per_user",
            )
            self.assertEqual(dup_res["status"], "error")
            self.assertIn("already exists", dup_res["error"])

            # Decline flow -> zero servers created
            res2 = self._call_install(
                self.internal_thread,
                self.internal_user,
                name="Declined MCP",
                url="https://declined-mcp.example.com/mcp",
                transport="http",
                auth_type="oauth",
                auth_scope="per_user",
            )
            req2 = self.InstallReq.sudo().search([("token", "=", res2["token"])])
            req2.with_user(self.internal_user)._deny_or_cancel(outcome="denied")
            self.assertEqual(req2.state, "denied")
            self.assertFalse(
                self.Server.sudo().search([("url", "=", "https://declined-mcp.example.com/mcp")])
            )

    def test_03_permission_isolation_stdio_and_secret_rejection(self):
        with patch("socket.getaddrinfo", _mock_public_dns):
            # Portal user rejected with AccessError
            with self.assertRaises(AccessError):
                self.AITools.with_user(self.portal_user).install_mcp_plugin(
                    name="Portal Attempt",
                    url="https://portal-attempt.example.com/mcp",
                )

            # Ordinary internal user cannot install tenant-wide (shared) client
            shared_res = self._call_install(
                self.internal_thread,
                self.internal_user,
                name="Shared Attempt",
                url="https://shared-attempt.example.com/mcp",
                auth_scope="shared",
                auth_type="none",
            )
            self.assertEqual(shared_res["status"], "error")
            self.assertIn("administrator", shared_res["error"].lower())

            # Admin CAN propose & confirm a shared client
            admin_res = self._call_install(
                self.admin_thread,
                self.admin_user,
                name="Admin Shared MCP",
                url="https://admin-shared.example.com/mcp",
                auth_scope="shared",
                auth_type="none",
            )
            self.assertEqual(admin_res["status"], "confirmation_required")
            admin_req = self.InstallReq.sudo().search([("token", "=", admin_res["token"])])
            created = admin_req.with_user(self.admin_user)._confirm_install()
            self.assertEqual(created["status"], "confirmed")

            # stdio transport rejected from model spec
            stdio_res = self._call_install(
                self.admin_thread,
                self.admin_user,
                name="Stdio Evil",
                url="https://stdio.example.com/mcp",
                transport="stdio",
            )
            self.assertEqual(stdio_res["status"], "error")

            # Model-supplied secrets rejected directly by shared validator
            with self.assertRaises(ValidationError):
                self.Server._validate_and_normalize_client_spec(
                    {
                        "name": "Secret Leak Attempt",
                        "url": "https://secret.example.com/mcp",
                        "bearer_token": "super-secret-token",
                    },
                    actor_user=self.admin_user,
                    resolve_dns=True,
                )

            # Ordinary user cannot set privileged always_include or portal_ai_safe='true'
            priv_res = self._call_install(
                self.internal_thread,
                self.internal_user,
                name="Privileged Rule Attempt",
                url="https://priv-rule.example.com/mcp",
                auth_scope="per_user",
                auth_type="oauth",
                tool_policy_rules=[
                    {
                        "name": "Expose portal",
                        "pattern": ".*",
                        "match_type": "regex",
                        "set_always_include": "always",
                        "set_portal_ai_safe": "true",
                    }
                ],
            )
            self.assertEqual(priv_res["status"], "error")
