"""Real multi-cursor & concurrency regression tests for MCP refresh isolation (mh-1800).

These tests deliberately use real independent ``registry.cursor()`` transactions
(not ``TransactionCase``'s shared ``TestCursor`` savepoint) so that PostgreSQL
``REPEATABLE READ`` outer transactions, isolated ``READ COMMITTED`` refresh
cursors, ``SELECT ... FOR UPDATE`` serialization, and outer rollbacks are all
exercised identically to production.
"""

import threading
import time
from datetime import timedelta
from unittest.mock import patch

from requests.exceptions import Timeout

from odoo import SUPERUSER_ID, fields
from odoo.api import Environment
from odoo.orm.environments import Transaction
from odoo.sql_db import db_connect
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.llm_mcp.models import llm_mcp_http_client
from odoo.addons.llm_mcp.models.llm_mcp_http_client import MCPAuthError, MCPHttpClient
from odoo.addons.llm_mcp.models.llm_mcp_security import ACTOR_CONTEXT_KEY, sign_actor

from .fake_mcp_remote import BASE, MCP_URL, FakeMCPRemote


@tagged("post_install", "-at_install", "mh_1800")
class TestLLMMCPRefreshIsolation(TransactionCase):
    """Verify strict one-time refresh rotation across independent PostgreSQL cursors."""

    def setUp(self):
        super().setUp()
        self._committed_user_ids = []
        self._committed_server_ids = []
        self.addCleanup(self._cleanup_committed)

        self.remote = FakeMCPRemote()
        self.startPatcher(
            patch.object(llm_mcp_http_client.requests, "post", self.remote.post)
        )
        self.startPatcher(
            patch.object(llm_mcp_http_client.requests, "get", self.remote.get)
        )

        # Create committed test users and an unmanaged per-user OAuth server.
        with db_connect(self.env.cr.dbname).cursor() as cr:
            env = Environment(cr, SUPERUSER_ID, {})
            group_user = env.ref("base.group_user")
            user_a = env["res.users"].create(
                {
                    "name": "MH1800 Isolation A",
                    "login": "mh1800_iso_a",
                    "group_ids": [(6, 0, [group_user.id])],
                }
            )
            user_b = env["res.users"].create(
                {
                    "name": "MH1800 Isolation B",
                    "login": "mh1800_iso_b",
                    "group_ids": [(6, 0, [group_user.id])],
                }
            )
            server = env["llm.mcp.server"].create(
                {
                    "name": "MH1800 Strict Rotating OAuth",
                    "transport": "http",
                    "url": MCP_URL,
                    "auth_scope": "per_user",
                    "auth_type": "oauth",
                    "oauth_grant_type": "authorization_code",
                    "oauth_scope": "mcp:tools",
                    "oauth_issuer": BASE,
                    "oauth_token_endpoint": f"{BASE}/oauth/token",
                    "oauth_revocation_endpoint": f"{BASE}/oauth/revoke",
                    "oauth_client_id": "client-mh1800",
                    "tool_name_prefix": "mh1800",
                }
            )
            self.user_a_id = user_a.id
            self.user_b_id = user_b.id
            self.server_id = server.id
            self._committed_user_ids = [user_a.id, user_b.id]
            self._committed_server_ids = [server.id]
            cr.commit()

        self.addCleanup(MCPHttpClient.discard, self.server_id)

    def _cleanup_committed(self):
        with db_connect(self.env.cr.dbname).cursor() as cr:
            env = Environment(cr, SUPERUSER_ID, {})
            if self._committed_server_ids:
                servers = (
                    env["llm.mcp.server"]
                    .with_context(active_test=False)
                    .browse(self._committed_server_ids)
                    .exists()
                )
                if servers:
                    env["llm.tool"].with_context(active_test=False).search(
                        [("mcp_server_id", "in", servers.ids)]
                    ).unlink()
                    env["llm.mcp.user.credential"].search(
                        [("server_id", "in", servers.ids)]
                    ).unlink()
                    servers.unlink()
            if self._committed_user_ids:
                users = (
                    env["res.users"]
                    .with_context(active_test=False)
                    .browse(self._committed_user_ids)
                    .exists()
                )
                partners = users.mapped("partner_id")
                if users:
                    users.unlink()
                if partners.exists():
                    partners.exists().unlink()
            cr.commit()

    def _seed_grant(self, user_id, identity, *, expired=False):
        access, refresh = self.remote.issue(identity)
        with db_connect(self.env.cr.dbname).cursor() as cr:
            env = Environment(cr, SUPERUSER_ID, {})
            server = env["llm.mcp.server"].browse(self.server_id)
            user = env["res.users"].browse(user_id)
            cred = env["llm.mcp.user.credential"]._store_grant(
                server,
                user,
                "oauth",
                {
                    "access_token": access,
                    "refresh_token": refresh,
                    "expires_in": 3600,
                    "scope": "mcp:tools",
                },
            )
            if expired:
                cred.write(
                    {"token_expiry": fields.Datetime.now() - timedelta(minutes=5)}
                )
            cred_id = cred.id
            cr.commit()
        return cred_id, access, refresh

    def _actor_env(self, cr, user_id):
        if cr.transaction is None:
            cr.transaction = Transaction(self.env.registry)
        actor_token = sign_actor(
            self.env(cr=cr, user=SUPERUSER_ID, context={}), user_id
        )
        return self.env(
            cr=cr, user=user_id, context={ACTOR_CONTEXT_KEY: actor_token}
        )

    def test_01_expired_refresh_single_outer_repeatable_read_tx(self):
        """Expired access + initialize -> initialized -> tools/list -> tools/call in one tx."""
        cred_id, old_access, old_refresh = self._seed_grant(
            self.user_a_id, "mgmt_a", expired=True
        )
        self.remote.seen_tokens.clear()
        self.remote.calls.clear()
        self.remote.refresh_calls = 0

        with db_connect(self.env.cr.dbname).cursor() as outer_cr:
            outer_env = self._actor_env(outer_cr, self.user_a_id)
            # Pre-read credential in outer REPEATABLE READ tx to cache stale values.
            cached_cred = outer_env["llm.mcp.user.credential"].sudo().browse(cred_id)
            self.assertEqual(cached_cred.state, "connected")
            self.assertEqual(cached_cred._decrypt("access_token_enc"), old_access)

            outer_server = outer_env["llm.mcp.server"].browse(self.server_id)
            tools = outer_server.list_tools()
            self.assertTrue(tools)
            res = outer_server.execute_tool("odoo_record_retriever", {"limit": 1})
            self.assertNotIn("error", res)
            self.assertEqual(res["identity"], "mgmt_a")
            outer_cr.commit()

        self.assertEqual(self.remote.refresh_calls, 1)
        self.assertEqual(
            [m for (_id, m, _t) in self.remote.calls],
            ["initialize", "notifications/initialized", "tools/list", "tools/call"],
        )
        # Every MCP HTTP request must carry the single newly rotated access token.
        self.assertEqual(len(set(self.remote.seen_tokens)), 1)
        new_access = self.remote.seen_tokens[0]
        self.assertNotEqual(new_access, old_access)

        with db_connect(self.env.cr.dbname).cursor() as check_cr:
            check_env = Environment(check_cr, SUPERUSER_ID, {})
            cred = check_env["llm.mcp.user.credential"].browse(cred_id)
            self.assertEqual(cred.state, "connected")
            self.assertFalse(cred.last_error)
            self.assertEqual(cred._decrypt("access_token_enc"), new_access)
            self.assertNotEqual(cred._decrypt("refresh_token_enc"), old_refresh)

    def test_02_401_retry_carries_fresh_token_and_survives_outer_rollback(self):
        """401 forces one refresh, carries fresh token into retry, survives outer rollback."""
        cred_id, old_access, old_refresh = self._seed_grant(
            self.user_a_id, "mgmt_a", expired=False
        )
        self.remote.invalidate("mgmt_a")
        self.remote.seen_tokens.clear()
        self.remote.calls.clear()
        self.remote.refresh_calls = 0

        with db_connect(self.env.cr.dbname).cursor() as outer_cr:
            outer_env = self._actor_env(outer_cr, self.user_a_id)
            # Cache stale unexpired credential in outer REPEATABLE READ snapshot.
            cached_cred = outer_env["llm.mcp.user.credential"].sudo().browse(cred_id)
            self.assertEqual(cached_cred._decrypt("access_token_enc"), old_access)

            outer_server = outer_env["llm.mcp.server"].browse(self.server_id)
            outer_server.list_tools()
            res = outer_server.execute_tool("odoo_record_retriever", {"limit": 1})
            self.assertNotIn("error", res)
            # Roll back outer business transaction!
            outer_cr.rollback()

        self.assertEqual(self.remote.refresh_calls, 1)
        # First attempt sent old_access (401); all 4 subsequent MCP requests carried new_access.
        self.assertEqual(self.remote.seen_tokens[0], old_access)
        new_tokens = set(self.remote.seen_tokens[1:])
        self.assertEqual(len(new_tokens), 1)
        new_access = next(iter(new_tokens))
        self.assertNotEqual(new_access, old_access)

        # Rotated access AND refresh tokens must persist despite outer rollback.
        with db_connect(self.env.cr.dbname).cursor() as check_cr:
            check_env = Environment(check_cr, SUPERUSER_ID, {})
            cred = check_env["llm.mcp.user.credential"].browse(cred_id)
            self.assertEqual(cred.state, "connected")
            self.assertEqual(cred._decrypt("access_token_enc"), new_access)
            self.assertNotEqual(cred._decrypt("refresh_token_enc"), old_refresh)

    def test_03_concurrent_workers_serialize_refresh_no_replay_and_user_isolation(self):
        """Two concurrent workers on User A serialize to 1 refresh; User B stays isolated."""
        cred_a_id, _old_at_a, old_rt_a = self._seed_grant(
            self.user_a_id, "mgmt_a", expired=True
        )
        cred_b_id, _old_at_b, _old_rt_b = self._seed_grant(
            self.user_b_id, "mgmt_b", expired=True
        )
        self.remote.refresh_calls = 0

        orig_token = self.remote._token
        refresh_identities = []
        lock = threading.Lock()

        def slow_token(data):
            if data.get("grant_type") == "refresh_token":
                time.sleep(0.15)
            resp = orig_token(data)
            with lock:
                refresh_identities.append((data.get("refresh_token"), resp.status_code))
            return resp

        barrier = threading.Barrier(3)
        results = {}
        errors = []

        def worker(key, cred_id, user_id):
            try:
                with db_connect(self.env.cr.dbname).cursor() as cr:
                    env = self._actor_env(cr, user_id)
                    cred = env["llm.mcp.user.credential"].sudo().browse(cred_id)
                    # Force outer REPEATABLE READ snapshot before barrier.
                    _ = cred.state
                    barrier.wait(timeout=10)
                    token = cred._get_access_token()
                    results[key] = token
                    cr.rollback()
            except Exception as exc:  # noqa: BLE001
                errors.append((key, exc))

        with patch.object(self.remote, "_token", side_effect=slow_token):
            threads = [
                threading.Thread(target=worker, args=("a1", cred_a_id, self.user_a_id)),
                threading.Thread(target=worker, args=("a2", cred_a_id, self.user_a_id)),
                threading.Thread(target=worker, args=("b1", cred_b_id, self.user_b_id)),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=20)

        self.assertFalse(errors, f"Concurrent refresh errors: {errors}")
        # Both User A workers must receive the exact same new User A token.
        self.assertEqual(results["a1"], results["a2"])
        self.assertTrue(results["a1"].startswith("at-mgmt_a-"))
        # User B must receive User B's own token (zero cross-user leakage).
        self.assertTrue(results["b1"].startswith("at-mgmt_b-"))
        self.assertNotEqual(results["a1"], results["b1"])
        # Exactly 2 refresh calls total (1 for User A, 1 for User B) — zero replay!
        self.assertEqual(len(refresh_identities), 2)
        self.assertTrue(all(status == 200 for (_rt, status) in refresh_identities))
        self.assertEqual(
            sum(1 for (rt, _s) in refresh_identities if rt == old_rt_a), 1
        )

    def test_04_stale_rejection_cannot_clobber_newer_valid_grant(self):
        """A stale 401 _mark_rejected for an older ciphertext never clobbers a newer grant."""
        cred_id, _old_at, _old_rt = self._seed_grant(
            self.user_a_id, "mgmt_a", expired=True
        )
        with db_connect(self.env.cr.dbname).cursor() as cr:
            env = Environment(cr, SUPERUSER_ID, {})
            cred = env["llm.mcp.user.credential"].browse(cred_id)
            stale_cipher = cred.access_token_enc
            # Refresh succeeds in isolated cursor -> new ciphertext committed.
            new_token = cred._get_access_token()
            self.assertTrue(new_token.startswith("at-mgmt_a-"))
            # Stale worker attempts to mark the old ciphertext rejected.
            cred._mark_rejected(
                "expired",
                "stale 401 from old token",
                clear_tokens=True,
                expected_access_cipher=stale_cipher,
            )
            cr.rollback()

        with db_connect(self.env.cr.dbname).cursor() as check_cr:
            check_env = Environment(check_cr, SUPERUSER_ID, {})
            cred = check_env["llm.mcp.user.credential"].browse(cred_id)
            self.assertEqual(cred.state, "connected")
            self.assertEqual(cred._decrypt("access_token_enc"), new_token)

    def test_05_unmanaged_invalid_grant_and_no_retry_on_ambiguous_tool_transport_error(self):
        """Unmanaged OAuth keeps manual reconnect on invalid_grant; transport timeout never retries tools/call."""
        cred_id, _old_at, _old_rt = self._seed_grant(
            self.user_a_id, "mgmt_a", expired=True
        )
        self.remote.refresh.clear()

        with db_connect(self.env.cr.dbname).cursor() as outer_cr:
            outer_env = self._actor_env(outer_cr, self.user_a_id)
            outer_server = outer_env["llm.mcp.server"].browse(self.server_id)
            with self.assertRaises(UserError) as ctx:
                outer_server.list_tools()
            self.assertIn("Reconnect your account", str(ctx.exception))
            outer_cr.rollback()

        with db_connect(self.env.cr.dbname).cursor() as check_cr:
            check_env = Environment(check_cr, SUPERUSER_ID, {})
            cred = check_env["llm.mcp.user.credential"].browse(cred_id)
            self.assertEqual(cred.state, "expired")

        # Re-seed connected grant and verify transport timeout during tools/call is NOT retried.
        self._seed_grant(self.user_a_id, "mgmt_a", expired=False)
        with db_connect(self.env.cr.dbname).cursor() as outer_cr:
            outer_env = self._actor_env(outer_cr, self.user_a_id)
            outer_server = outer_env["llm.mcp.server"].browse(self.server_id)
            outer_server.list_tools()
            outer_cr.commit()

        tool_post_count = 0
        orig_post = self.remote.post

        def timeout_on_tool_call(url, json=None, **kwargs):
            nonlocal tool_post_count
            if url == MCP_URL and (json or {}).get("method") == "tools/call":
                tool_post_count += 1
                raise Timeout("ambiguous read timeout after tool dispatch")
            return orig_post(url, json=json, **kwargs)

        with patch.object(llm_mcp_http_client.requests, "post", side_effect=timeout_on_tool_call):
            with db_connect(self.env.cr.dbname).cursor() as outer_cr:
                outer_env = self._actor_env(outer_cr, self.user_a_id)
                outer_server = outer_env["llm.mcp.server"].browse(self.server_id)
                res = outer_server.execute_tool("odoo_record_retriever", {"limit": 1})
                self.assertIn("error", res)
                outer_cr.rollback()

        self.assertEqual(tool_post_count, 1)
