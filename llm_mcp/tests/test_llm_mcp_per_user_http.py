import json
from unittest.mock import patch
from urllib.parse import urlencode

from odoo.tests import HttpCase, new_test_user, tagged

from odoo.addons.llm_mcp.models import llm_mcp_http_client
from odoo.addons.llm_mcp.models.llm_mcp_http_client import MCPHttpClient
from odoo.addons.llm_mcp.models.llm_mcp_security import (
    ACTOR_CONTEXT_KEY,
    verify_actor,
)
from odoo.addons.llm_thread.controllers.main import LLMThreadController

from .fake_mcp_remote import MCP_URL, FakeMCPRemote


@tagged("post_install", "-at_install")
class TestLLMMCPPerUserHttp(HttpCase):
    """OAuth callback and chat route through real Odoo HTTP sessions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user_a = new_test_user(
            cls.env, login="mcp_http_a", groups="base.group_user", name="HTTP A"
        )
        cls.user_b = new_test_user(
            cls.env, login="mcp_http_b", groups="base.group_user", name="HTTP B"
        )
        cls.server = cls.env["llm.mcp.server"].create(
            {
                "name": "Management HTTP",
                "transport": "http",
                "url": MCP_URL,
                "auth_scope": "per_user",
                "auth_type": "oauth",
                "oauth_grant_type": "authorization_code",
                "oauth_scope": "mcp:tools",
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

    def _connect_action(self):
        response = self.url_open(
            "/web/dataset/call_button",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "call",
                    "params": {
                        "model": "llm.mcp.server",
                        "method": "action_user_connect",
                        "args": [[self.server.id]],
                        "kwargs": {},
                    },
                }
            ),
            headers={"Content-Type": "application/json"},
        )
        body = response.json()
        self.assertNotIn("error", body, body.get("error"))
        return body["result"]

    def _callback(self, params):
        return self.url_open(
            "/mcp/client/oauth/callback?" + urlencode(params), allow_redirects=False
        )

    def _cred(self, user):
        return (
            self.env["llm.mcp.user.credential"]
            .sudo()
            .search([("server_id", "=", self.server.id), ("user_id", "=", user.id)])
        )

    def test_callback_bound_to_browser_session(self):
        self.authenticate("mcp_http_a", "mcp_http_a")
        params = self.remote.authorize(self._connect_action()["url"], "mgmt_a")
        response = self._callback(params)
        self.assertIn(response.status_code, (302, 303))
        self.assertIn(
            "action=llm_mcp.action_llm_mcp_user_connections",
            response.headers["Location"],
        )
        self.assertEqual(self._cred(self.user_a).state, "connected")

        replay = self._callback(params)
        self.assertEqual(replay.status_code, 400)
        self.assertIn("already used", replay.text)

        params = self.remote.authorize(self._connect_action()["url"], "mgmt_a")
        self.authenticate("mcp_http_a", "mcp_http_a")  # new browser session
        other_session = self._callback(params)
        self.assertEqual(other_session.status_code, 400)
        self.assertIn("another browser session", other_session.text)

        params = self.remote.authorize(self._connect_action()["url"], "mgmt_a")
        self.authenticate("mcp_http_b", "mcp_http_b")
        other_user = self._callback(params)
        self.assertEqual(other_user.status_code, 400)
        self.assertFalse(self._cred(self.user_b))

    def test_callback_escapes_provider_error(self):
        self.authenticate("mcp_http_a", "mcp_http_a")
        state = self.remote.authorize(self._connect_action()["url"], "mgmt_a")["state"]
        response = self._callback(
            {
                "state": state,
                "error": "access_denied",
                "error_description": "<script>alert(1)</script>",
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("<script>", response.text)
        self.assertIn("&lt;script&gt;", response.text)

    def test_chat_route_signs_the_session_user_as_actor(self):
        seen = {}

        def capture(cls, dbname, env, thread_id, user_message_body, **kwargs):
            seen["uid"] = env.uid
            seen["actor"] = verify_actor(env, env.context.get(ACTOR_CONTEXT_KEY))
            yield b"data: {}\n\n"

        self.authenticate("mcp_http_a", "mcp_http_a")
        with patch.object(
            LLMThreadController, "_llm_thread_generate", classmethod(capture)
        ):
            response = self.url_open("/llm/thread/generate?thread_id=1&message=hi")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen, {"uid": self.user_a.id, "actor": self.user_a.id})
