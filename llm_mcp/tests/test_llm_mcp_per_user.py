import importlib.util
import os
import time
from datetime import timedelta
from unittest.mock import patch

from odoo import SUPERUSER_ID, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.llm_mcp.models import llm_mcp_http_client
from odoo.addons.llm_mcp.models.llm_mcp_http_client import MCPHttpClient
from odoo.addons.llm_mcp.models.llm_mcp_security import (
    ACTOR_CONTEXT_KEY,
    resolve_actor_uid,
    sign_actor,
)

from .fake_mcp_remote import MCP_URL, FakeMCPRemote


@tagged("post_install", "-at_install")
class TestLLMMCPPerUser(TransactionCase):
    """Per-user outbound MCP authentication (mh-1523)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not cls.registry.in_test_mode():
            cls.registry.enter_test_mode(cls.cr)
            cls.addClassCleanup(cls.registry.leave_test_mode)
        cls.user_a = new_test_user(
            cls.env, login="mcp_tenant_a", groups="base.group_user", name="Tenant A"
        )
        cls.user_b = new_test_user(
            cls.env, login="mcp_tenant_b", groups="base.group_user", name="Tenant B"
        )
        cls.admin = new_test_user(
            cls.env,
            login="mcp_tenant_admin",
            groups="base.group_user,base.group_system,base.group_allow_export",
            name="Tenant Admin",
        )
        cls.server = cls.env["llm.mcp.server"].create(
            {
                "name": "Management",
                "transport": "http",
                "url": MCP_URL,
                "auth_scope": "per_user",
                "auth_type": "oauth",
                "oauth_grant_type": "authorization_code",
                "oauth_scope": "mcp:tools",
                "tool_name_prefix": "mh",
            }
        )

    def setUp(self):
        super().setUp()
        self.remote = FakeMCPRemote()
        self.startPatcher(
            patch.object(llm_mcp_http_client.requests, "post", self.remote.post)
        )
        self.startPatcher(
            patch.object(llm_mcp_http_client.requests, "get", self.remote.get)
        )
        self.addCleanup(MCPHttpClient.discard, self.server.id)
        self.sessions = {}

    # -- helpers -------------------------------------------------------------

    def _as(self, user, actor=True):
        """Server as ``user`` with a signed actor, like the chat route sets."""
        ctx = {ACTOR_CONTEXT_KEY: sign_actor(self.env, user.id)} if actor else {}
        return self.server.with_user(user).with_context(**ctx)

    def _session(self, user, name="default"):
        return self.sessions.setdefault((user.id, name), {})

    def _connect(self, user, identity, session_name="default"):
        session = self._session(user, session_name)
        action = self.server.with_user(user)._start_oauth_authorization(
            "per_user", session
        )
        params = self.remote.authorize(action["url"], identity)
        result = (
            self.env["llm.mcp.server"].with_user(user)._oauth_callback(params, session)
        )
        self.assertEqual(result["status"], "connected", result.get("message"))
        return self._cred(user)

    def _cred(self, user):
        return (
            self.env["llm.mcp.user.credential"]
            .sudo()
            .search([("server_id", "=", self.server.id), ("user_id", "=", user.id)])
        )

    def _tool(self, remote_name="odoo_record_retriever"):
        return (
            self.env["llm.tool"]
            .sudo()
            .search(
                [
                    ("mcp_server_id", "=", self.server.id),
                    ("mcp_remote_name", "=", remote_name),
                ]
            )
        )

    def _call(self, user, remote_name="odoo_record_retriever", **ctx_actor):
        return self._as(user, **ctx_actor).execute_tool(remote_name, {"limit": 1})

    # -- configuration and migration -------------------------------------

    def test_default_scope_is_shared(self):
        server = self.env["llm.mcp.server"].create(
            {"name": "Legacy", "transport": "http", "url": "https://x.example/mcp"}
        )
        self.assertEqual(server.auth_scope, "shared")

    def test_migration_sets_shared_and_remote_names(self):
        server = self.env["llm.mcp.server"].create(
            {"name": "Old", "transport": "http", "url": "https://old.example/mcp"}
        )
        tool = self.env["llm.tool"].create(
            {
                "name": "legacy_remote_tool",
                "description": "x",
                "implementation": "mcp",
                "mcp_server_id": server.id,
            }
        )
        self.env.flush_all()
        self.env.cr.execute(
            "ALTER TABLE llm_mcp_server ALTER COLUMN auth_scope DROP NOT NULL"
        )
        self.env.cr.execute(
            "UPDATE llm_mcp_server SET auth_scope = NULL, oauth_state = 'old' WHERE id = %s",
            [server.id],
        )
        self.env.cr.execute(
            "UPDATE llm_tool SET mcp_remote_name = NULL WHERE id = %s", [tool.id]
        )
        path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "migrations",
            "17.0.1.2.0",
            "post-migrate.py",
        )
        spec = importlib.util.spec_from_file_location("llm_mcp_post_migrate", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.migrate(self.env.cr, "17.0.1.1.0")
        self.env.invalidate_all()
        self.assertEqual(server.auth_scope, "shared")
        self.assertEqual(tool.mcp_remote_name, "legacy_remote_tool")
        self.assertFalse(server.sudo().oauth_state)

    def test_per_user_requires_user_grant_type(self):
        with self.assertRaises(ValidationError):
            self.server.oauth_grant_type = "client_credentials"
        with self.assertRaises(ValidationError):
            self.env["llm.mcp.server"].create(
                {
                    "name": "Stdio per user",
                    "transport": "stdio",
                    "command": "true",
                    "auth_scope": "per_user",
                }
            )

    def _assert_unreadable(self, record, field_name):
        """The value never reaches the user: refused, or masked by user_permissions."""
        try:
            value = record.read([field_name])[0][field_name]
        except AccessError:
            return
        self.assertFalse(value)

    def _assert_not_exported(self, record, field_name):
        """Same as ``_assert_unreadable`` for an export."""
        try:
            rows = record.export_data([field_name])["datas"]
        except AccessError:
            return
        self.assertFalse([value for row in rows for value in row if value])

    def test_shared_secret_fields_hidden_from_users(self):
        server = self.env["llm.mcp.server"].create(
            {
                "name": "Shared bearer",
                "transport": "http",
                "url": "https://shared.example/mcp",
                "auth_type": "bearer",
                "bearer_token": "shared-service-token",
            }
        )
        as_user = server.with_user(self.user_a)
        self._assert_unreadable(as_user, "bearer_token")
        self.assertNotIn("bearer_token", as_user.fields_get())
        self.assertFalse(hasattr(type(server), "get_http_access_token"))

    # -- encrypted storage ---------------------------------------------------

    def test_token_fields_refused_without_a_record(self):
        models = {
            "llm.mcp.user.credential": ["access_token_enc", "refresh_token_enc"],
            "llm.mcp.oauth.state": ["code_verifier_enc"],
        }
        for user in (self.user_a, self.admin):
            for model_name, names in models.items():
                model = self.env[model_name].with_user(user)
                allowed = model.check_field_access_rights("read", None)
                self.assertIn("user_id", allowed)
                for name in names:
                    self.assertNotIn(name, model.fields_get())
                    self.assertNotIn(name, allowed)
                    with self.assertRaises(AccessError):
                        model.check_field_access_rights("read", [name])
                    self.assertIn(name, model.sudo().check_field_access_rights("read", [name]))

    def test_tokens_cannot_be_grouped(self):
        cred = self.env["llm.mcp.user.credential"].create(
            {
                "server_id": self.server.id,
                "user_id": self.user_a.id,
                "auth_kind": "oauth",
                "access_token_enc": "v1:cipher",
            }
        )
        admin_model = cred.with_user(self.admin).browse()
        with self.assertRaises(AccessError):
            admin_model.read_group([], ["server_id"], ["access_token_enc"])
        self.assertTrue(admin_model.read_group([], ["server_id"], ["server_id"]))

    def test_tokens_encrypted_and_unreadable_even_by_admin(self):
        cred = self._connect(self.user_a, "mgmt_a")
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT access_token_enc, refresh_token_enc FROM llm_mcp_user_credential WHERE id = %s",
            [cred.id],
        )
        access_enc, refresh_enc = self.env.cr.fetchone()
        self.assertTrue(access_enc.startswith("v1:"))
        self.assertNotIn("at-mgmt_a", access_enc)
        self.assertNotIn("rt-mgmt_a", refresh_enc)
        for user in (self.user_a, self.admin):
            as_user = cred.with_user(user)
            self._assert_unreadable(as_user, "access_token_enc")
            self.assertNotIn("access_token_enc", as_user.fields_get())
            if user == self.user_a:
                with self.assertRaises(UserError):
                    as_user.export_data(["refresh_token_enc"])
            else:
                self._assert_not_exported(as_user, "refresh_token_enc")
        status = cred.with_user(self.admin).read(["state", "user_id", "token_expiry"])
        self.assertEqual(status[0]["state"], "connected")

    def test_ciphertext_swapped_to_other_user_does_not_decrypt(self):
        cred_a = self._connect(self.user_a, "mgmt_a")
        cred_b = self._connect(self.user_b, "mgmt_b")
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE llm_mcp_user_credential SET access_token_enc = %s WHERE id = %s",
            [cred_a.sudo().access_token_enc, cred_b.id],
        )
        self.env.invalidate_all()
        self.assertIsNone(cred_b._decrypt("access_token_enc"))

    def test_users_see_only_their_own_credentials(self):
        self._connect(self.user_a, "mgmt_a")
        self._connect(self.user_b, "mgmt_b")
        Cred = self.env["llm.mcp.user.credential"]
        on_server = [("server_id", "=", self.server.id)]
        self.assertEqual(Cred.with_user(self.user_a).search(on_server).user_id, self.user_a)
        self.assertEqual(len(Cred.with_user(self.admin).search(on_server)), 2)
        with self.assertRaises(AccessError):
            self._cred(self.user_b).with_user(self.user_a).action_disconnect()

    # -- OAuth callback binding ---------------------------------------------

    def test_authorization_request_uses_pkce_resource_and_registration(self):
        action = self.server.with_user(self.user_a)._start_oauth_authorization(
            "per_user", self._session(self.user_a)
        )
        url = action["url"]
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("resource=https%3A%2F%2Fmgmt.example.test%2Fmcp", url)
        self.assertTrue(self.server.sudo().oauth_client_registered)
        self.assertEqual(len(self.remote.clients), 1)
        state = (
            self.env["llm.mcp.oauth.state"]
            .sudo()
            .search([("user_id", "=", self.user_a.id)])
        )
        self.assertEqual(len(state), 1)
        self.assertNotIn(state.state_hash, url)

    def test_callback_connects_the_initiating_user(self):
        cred = self._connect(self.user_a, "mgmt_a")
        self.assertEqual(cred.state, "connected")
        self.assertEqual(cred.auth_kind, "oauth")
        self.assertEqual(cred.tool_ids, self._tool())
        self.assertFalse(self._cred(self.user_b))

    def test_state_replay_rejected(self):
        session = self._session(self.user_a)
        action = self.server.with_user(self.user_a)._start_oauth_authorization(
            "per_user", session
        )
        params = self.remote.authorize(action["url"], "mgmt_a")
        replay = dict(session)
        Server = self.env["llm.mcp.server"].with_user(self.user_a)
        self.assertEqual(Server._oauth_callback(params, session)["status"], "connected")
        second = Server._oauth_callback(params, replay)
        self.assertEqual(second["status"], "rejected")
        self.assertIn("already used", second["message"])

    def test_callback_from_another_session_rejected(self):
        action = self.server.with_user(self.user_a)._start_oauth_authorization(
            "per_user", self._session(self.user_a, "browser-1")
        )
        params = self.remote.authorize(action["url"], "mgmt_a")
        result = (
            self.env["llm.mcp.server"]
            .with_user(self.user_a)
            ._oauth_callback(params, self._session(self.user_a, "browser-2"))
        )
        self.assertEqual(result["status"], "rejected")
        self.assertIn("another browser session", result["message"])
        self.assertFalse(self._cred(self.user_a))
        retry = (
            self.env["llm.mcp.server"]
            .with_user(self.user_a)
            ._oauth_callback(params, self._session(self.user_a, "browser-1"))
        )
        self.assertEqual(retry["status"], "rejected", "state must be single use")

    def test_callback_by_another_user_rejected(self):
        session = self._session(self.user_a)
        action = self.server.with_user(self.user_a)._start_oauth_authorization(
            "per_user", session
        )
        params = self.remote.authorize(action["url"], "mgmt_a")
        result = (
            self.env["llm.mcp.server"]
            .with_user(self.user_b)
            ._oauth_callback(params, dict(session))
        )
        self.assertEqual(result["status"], "rejected")
        self.assertIn("another Odoo user", result["message"])
        self.assertFalse(self._cred(self.user_a) | self._cred(self.user_b))

    def test_expired_state_rejected(self):
        session = self._session(self.user_a)
        action = self.server.with_user(self.user_a)._start_oauth_authorization(
            "per_user", session
        )
        params = self.remote.authorize(action["url"], "mgmt_a")
        self.env["llm.mcp.oauth.state"].sudo().search([]).write(
            {"expires_at": fields.Datetime.now() - timedelta(seconds=1)}
        )
        result = (
            self.env["llm.mcp.server"]
            .with_user(self.user_a)
            ._oauth_callback(params, session)
        )
        self.assertEqual(result["status"], "rejected")
        self.assertIn("expired", result["message"])

    def test_authorization_error_recorded_without_tokens(self):
        session = self._session(self.user_a)
        action = self.server.with_user(self.user_a)._start_oauth_authorization(
            "per_user", session
        )
        state = self.remote.authorize(action["url"], "mgmt_a")["state"]
        result = (
            self.env["llm.mcp.server"]
            .with_user(self.user_a)
            ._oauth_callback({"state": state, "error": "access_denied"}, session)
        )
        self.assertEqual(result["status"], "rejected")
        cred = self._cred(self.user_a)
        self.assertEqual(cred.state, "error")
        self.assertIn("access_denied", cred.last_error)

    def test_missing_scope_needs_reconnect(self):
        self.remote.token_scope = "openid"
        cred = self._connect(self.user_a, "mgmt_a")
        self.assertEqual(cred.state, "error")
        self.assertIn("mcp:tools", cred.last_error)
        result = self._call(self.user_a)
        self.assertIn("Reconnect", result["error"])

    def test_discovery_rejects_wrong_resource_issuer_and_plain_http(self):
        self.remote.prm_resource = "https://other.example.test/mcp"
        with self.assertRaisesRegex(UserError, "Protected resource metadata is for"):
            self.server._start_oauth_authorization("per_user", {})
        self.remote.prm_resource = MCP_URL
        self.remote.issuer = "https://evil.example.test"
        with self.assertRaises(UserError):
            self.server._start_oauth_authorization("per_user", {})
        plain = self.env["llm.mcp.server"].create(
            {
                "name": "Plain HTTP",
                "transport": "http",
                "url": "http://mgmt.example.test/mcp",
                "auth_scope": "per_user",
                "auth_type": "oauth",
                "oauth_grant_type": "authorization_code",
            }
        )
        with self.assertRaisesRegex(UserError, "HTTPS"):
            plain._start_oauth_authorization("per_user", {})

    # -- isolation of credentials, sessions and tools --------------------------

    def test_each_user_calls_with_their_own_identity(self):
        self._connect(self.user_a, "mgmt_a")
        self._connect(self.user_b, "mgmt_b")
        result_a = self._call(self.user_a)
        result_b = self._call(self.user_b)
        self.assertEqual(result_a["identity"], "mgmt_a")
        self.assertEqual(result_a["records"][0]["name"], "Company A Contact")
        self.assertEqual(result_b["identity"], "mgmt_b")
        self.assertEqual(result_b["records"][0]["name"], "Company B Contact")

    def test_missing_grant_never_falls_back_to_shared_token(self):
        self.server.sudo().bearer_token = "shared-service-token"
        self._connect(self.user_a, "mgmt_a")
        result = self._call(self.user_b)
        self.assertIn("not connected", result["error"])
        self.assertNotIn("shared-service-token", self.remote.seen_tokens)
        self.assertNotIn("mgmt_b", {identity for identity, *__ in self.remote.calls})

    def test_session_cache_partitioned_by_user_and_grant(self):
        cred_a = self._connect(self.user_a, "mgmt_a")
        cred_b = self._connect(self.user_b, "mgmt_b")
        self._call(self.user_a)
        self._call(self.user_b)
        key_a = MCPHttpClient.cache_key_for(self.server.id, cred_a)
        key_b = MCPHttpClient.cache_key_for(self.server.id, cred_b)
        self.assertNotEqual(key_a, key_b)
        self.assertEqual(MCPHttpClient._instances[key_a].session_id, "session-mgmt_a")
        self.assertEqual(MCPHttpClient._instances[key_b].session_id, "session-mgmt_b")
        self._connect(self.user_a, "mgmt_a")
        self.assertNotIn(key_a, MCPHttpClient._instances, "reconnect drops old session")
        self.assertIn(key_b, MCPHttpClient._instances)
        self.assertNotEqual(
            MCPHttpClient.cache_key_for(self.server.id, self._cred(self.user_a)), key_a
        )

    def test_tool_discovery_is_per_identity(self):
        self._connect(self.user_a, "mgmt_a")
        self._connect(self.user_b, "mgmt_b")
        b_only = self._tool("b_only_report")
        self.assertEqual(b_only.name, "mh_b_only_report")
        Tool = self.env["llm.tool"]
        visible_a = Tool.with_user(self.user_a).search(
            [("mcp_server_id", "=", self.server.id)]
        )
        visible_b = Tool.with_user(self.user_b).search(
            [("mcp_server_id", "=", self.server.id)]
        )
        self.assertEqual(visible_a.mapped("mcp_remote_name"), ["odoo_record_retriever"])
        self.assertEqual(
            sorted(visible_b.mapped("mcp_remote_name")),
            ["b_only_report", "odoo_record_retriever"],
        )
        result = self._call(self.user_a, "b_only_report")
        self.assertIn("not available to your account", result["error"])
        self.assertEqual(self._call(self.user_b, "b_only_report")["identity"], "mgmt_b")
        user_c = new_test_user(self.env, login="mcp_tenant_c", groups="base.group_user")
        self.assertFalse(
            Tool.with_user(user_c).search([("mcp_server_id", "=", self.server.id)])
        )

    def test_remote_name_collision_gets_local_prefix(self):
        self.server.sudo().tool_name_prefix = False
        if (
            not self.env["llm.tool"]
            .with_context(active_test=False)
            .search([("name", "=", "odoo_record_retriever")])
        ):
            self.env["llm.tool"].create(
                {"name": "odoo_record_retriever", "description": "Local tool"}
            )
        self._connect(self.user_a, "mgmt_a")
        tool = self._tool()
        self.assertEqual(tool.name, f"mcp{self.server.id}_odoo_record_retriever")
        result = (
            tool.with_user(self.user_a)
            .with_context(**{ACTOR_CONTEXT_KEY: sign_actor(self.env, self.user_a.id)})
            .execute({})
        )
        self.assertEqual(result["identity"], "mgmt_a")
        self.assertEqual(self.remote.calls[-1][2], "odoo_record_retriever")

    # -- actor ------------------------------------------------------------------

    def test_actor_must_be_proven(self):
        self._connect(self.user_a, "mgmt_a")
        result = self._call(self.user_a, actor=False)
        self.assertIn("could not be verified", result["error"])
        self.assertEqual(self.remote.calls[-1][1], "tools/list", "no tools/call sent")

    def test_swapped_actor_rejected(self):
        self._connect(self.user_a, "mgmt_a")
        self._connect(self.user_b, "mgmt_b")
        token_a = sign_actor(self.env, self.user_a.id)
        swapped = self.server.with_user(self.user_b).with_context(
            **{ACTOR_CONTEXT_KEY: token_a}
        )
        self.assertIsNone(resolve_actor_uid(swapped.env))
        result = swapped.execute_tool("odoo_record_retriever", {})
        self.assertIn("could not be verified", result["error"])
        forged = token_a.rsplit(":", 1)[0] + ":" + "0" * 64
        self.assertIsNone(
            resolve_actor_uid(
                self.server.with_user(self.user_a)
                .with_context(**{ACTOR_CONTEXT_KEY: forged})
                .env
            )
        )
        expired = sign_actor(self.env, self.user_a.id, ttl=-1)
        self.assertIsNone(
            resolve_actor_uid(
                self.server.with_user(self.user_a)
                .with_context(**{ACTOR_CONTEXT_KEY: expired})
                .env
            )
        )

    def test_background_handoff_keeps_initiating_user(self):
        self._connect(self.user_a, "mgmt_a")
        self._connect(self.user_b, "mgmt_b")
        handoff = (
            self.server.with_user(self.user_a)
            .with_context(**{ACTOR_CONTEXT_KEY: sign_actor(self.env, self.user_a.id)})
            ._mcp_actor_context()
        )
        worker = self.server.with_user(SUPERUSER_ID).with_context(**handoff)
        self.assertEqual(
            worker.execute_tool("odoo_record_retriever", {})["identity"], "mgmt_a"
        )
        cron = self.server.with_user(SUPERUSER_ID)
        self.assertIn(
            "could not be verified",
            cron.execute_tool("odoo_record_retriever", {})["error"],
        )
        sudo_b = self.server.with_user(self.user_b).sudo().with_context(**handoff)
        self.assertIn(
            "could not be verified",
            sudo_b.execute_tool("odoo_record_retriever", {})["error"],
            "a handoff token for A cannot run as B",
        )

    def test_portal_and_inactive_actor_blocked(self):
        portal = new_test_user(self.env, login="mcp_portal", groups="base.group_portal")
        ctx = {ACTOR_CONTEXT_KEY: sign_actor(self.env, portal.id)}
        result = (
            self.server.with_user(SUPERUSER_ID)
            .with_context(**ctx)
            .execute_tool("odoo_record_retriever", {})
        )
        self.assertIn("could not be verified", result["error"])

    # -- refresh -------------------------------------------------------------------

    def test_expired_access_token_refreshes_and_rotates(self):
        cred = self._connect(self.user_a, "mgmt_a")
        old_refresh = cred._decrypt("refresh_token_enc")
        cred.sudo().token_expiry = fields.Datetime.now() - timedelta(minutes=1)
        self.assertEqual(self._call(self.user_a)["identity"], "mgmt_a")
        self.assertEqual(self.remote.refresh_calls, 1)
        cred.invalidate_recordset()
        self.assertNotEqual(cred._decrypt("refresh_token_enc"), old_refresh)
        self.assertGreater(cred.token_expiry, fields.Datetime.now())

    def test_refresh_after_another_worker_reuses_new_token(self):
        cred = self._connect(self.user_a, "mgmt_a")
        stale_cipher = cred.sudo().access_token_enc
        new_access, __ = self.remote.issue("mgmt_a")
        cred.sudo().write(
            self.env["llm.mcp.user.credential"]._token_vals(
                self.server,
                self.user_a,
                {"access_token": new_access, "expires_in": 3600},
            )
        )
        token = cred._refresh_access_token(stale_cipher)
        self.assertEqual(token, new_access)
        self.assertEqual(self.remote.refresh_calls, 0)

    def test_401_triggers_one_refresh_then_retry(self):
        self._connect(self.user_a, "mgmt_a")
        self.remote.invalidate("mgmt_a")
        self.assertEqual(self._call(self.user_a)["identity"], "mgmt_a")
        self.assertEqual(self.remote.refresh_calls, 1)

    def test_revoked_refresh_token_marks_expired(self):
        cred = self._connect(self.user_a, "mgmt_a")
        self._connect(self.user_b, "mgmt_b")
        self.remote.invalidate("mgmt_a")
        self.remote.refresh_error = "invalid_grant"
        result = self._call(self.user_a)
        self.assertIn("Reconnect", result["error"])
        cred.invalidate_recordset()
        self.assertEqual(cred.state, "expired")
        self.assertFalse(cred.sudo().access_token_enc)
        self.remote.refresh_error = None
        self.assertEqual(self._call(self.user_b)["identity"], "mgmt_b")

    def test_403_insufficient_scope_guidance(self):
        cred = self._connect(self.user_a, "mgmt_a")
        self._call(self.user_a)
        self.remote.forced_status = (
            403,
            'Bearer error="insufficient_scope", scope="mcp:tools mcp:admin"',
        )
        result = self._call(self.user_a)
        self.assertIn("mcp:admin", result["error"])
        self.assertIn("Reconnect", result["error"])
        cred.invalidate_recordset()
        self.assertEqual(cred.state, "error")

    def test_plain_403_keeps_grant(self):
        cred = self._connect(self.user_a, "mgmt_a")
        self._call(self.user_a)
        self.remote.forced_status = (403, 'Bearer error="forbidden"')
        result = self._call(self.user_a)
        self.assertIn("HTTP 403", result["error"])
        cred.invalidate_recordset()
        self.assertEqual(cred.state, "connected")

    def test_error_bodies_mask_tokens(self):
        cred = self._connect(self.user_a, "mgmt_a")
        token = cred._decrypt("access_token_enc")
        original = self.remote._mcp

        def leaky(payload, headers):
            response = original(payload, headers)
            if payload.get("method") == "tools/call":
                response.status_code = 500
                response.text = f"internal error for {token}"
            return response

        self.remote._mcp = leaky
        result = self._call(self.user_a)
        self.assertNotIn(token, result["error"])
        self.assertIn("***", result["error"])

    # -- revoke / disconnect -----------------------------------------------------

    def test_disconnect_revokes_only_that_user(self):
        cred_a = self._connect(self.user_a, "mgmt_a")
        self._connect(self.user_b, "mgmt_b")
        self._call(self.user_a)
        self._call(self.user_b)
        key_a = MCPHttpClient.cache_key_for(self.server.id, cred_a)
        access_a = cred_a._decrypt("access_token_enc")
        self.server.with_user(self.user_a).action_user_disconnect()
        self.assertFalse(self._cred(self.user_a))
        self.assertIn(access_a, self.remote.revoked)
        self.assertNotIn(key_a, MCPHttpClient._instances)
        self.assertIn("not connected", self._call(self.user_a)["error"])
        self.assertEqual(self._call(self.user_b)["identity"], "mgmt_b")
        self.assertTrue(self._tool("b_only_report"))

    def test_admin_revokes_one_user_without_seeing_token(self):
        self._connect(self.user_a, "mgmt_a")
        self._connect(self.user_b, "mgmt_b")
        self._cred(self.user_a).with_user(self.admin).action_disconnect()
        self.assertFalse(self._cred(self.user_a))
        self.assertEqual(self._call(self.user_b)["identity"], "mgmt_b")
        self.assertIn(
            "not connected",
            self._as(self.admin).execute_tool("odoo_record_retriever", {})["error"],
        )

    def test_last_grant_removal_deletes_its_tools(self):
        self._connect(self.user_b, "mgmt_b")
        self.assertTrue(self._tool("b_only_report"))
        self.server.with_user(self.user_b).action_user_disconnect()
        self.assertFalse(self._tool("b_only_report"))

    def test_url_change_expires_user_grants(self):
        cred = self._connect(self.user_a, "mgmt_a")
        self.server.sudo().url = "https://mgmt.example.test/mcp2"
        cred.invalidate_recordset()
        self.assertEqual(cred.state, "expired")
        self.assertFalse(cred.sudo().access_token_enc)

    # -- personal bearer tokens -----------------------------------------------

    def test_personal_bearer_tokens(self):
        server = self.env["llm.mcp.server"].create(
            {
                "name": "Bearer per user",
                "transport": "http",
                "url": MCP_URL,
                "auth_scope": "per_user",
                "auth_type": "bearer",
                "bearer_token": "shared-service-token",
            }
        )
        self.addCleanup(MCPHttpClient.discard, server.id)
        Wizard = self.env["llm.mcp.user.bearer.wizard"].with_user(self.user_a)
        with self.assertRaisesRegex(UserError, "shared token"):
            Wizard.create({"server_id": server.id, "token": "shared-service-token"})
        access_a, __ = self.remote.issue("mgmt_a")
        wizard = Wizard.create({"server_id": server.id, "token": access_a})
        self.assertEqual(wizard.action_connect()["params"]["type"], "success")
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'llm_mcp_user_bearer_wizard' AND column_name = 'token'"
        )
        self.assertFalse(self.env.cr.fetchone(), "the wizard never stores the token")
        ctx = {ACTOR_CONTEXT_KEY: sign_actor(self.env, self.user_a.id)}
        result = (
            server.with_user(self.user_a)
            .with_context(**ctx)
            .execute_tool("odoo_record_retriever", {})
        )
        self.assertEqual(result["identity"], "mgmt_a")
        self.remote.invalidate("mgmt_a")
        result = (
            server.with_user(self.user_a)
            .with_context(**ctx)
            .execute_tool("odoo_record_retriever", {})
        )
        self.assertIn("HTTP 401", result["error"])
        self.assertIn("Reconnect", result["error"])

    def test_actor_token_ttl_parameter(self):
        self.env["ir.config_parameter"].sudo().set_param("llm_mcp.actor_token_ttl", "5")
        token = sign_actor(self.env, self.user_a.id)
        self.assertLessEqual(int(token.split(":")[1]), int(time.time()) + 5)
