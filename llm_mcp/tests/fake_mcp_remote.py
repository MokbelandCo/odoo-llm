"""In-process fake of a remote MCP resource server and its OAuth server.

Used by the per-user tests in place of the network. It issues opaque tokens
per remote identity, enforces PKCE S256, redirect URI and RFC 8707 resource on
the authorization code grant, rotates refresh tokens, supports RFC 7591
registration and RFC 7009 revocation, and answers MCP JSON-RPC with the
identity behind each bearer token. No real credential is involved.
"""

import base64
import itertools
import json
from hashlib import sha256
from urllib.parse import parse_qs, urlparse

BASE = "https://mgmt.example.test"
MCP_URL = f"{BASE}/mcp"


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, text=None):
        self.status_code = status_code
        self.headers = headers or {}
        if text is None:
            text = json.dumps(body) if body is not None else ""
            self.headers.setdefault("Content-Type", "application/json")
        self.text = text

    def json(self):
        return json.loads(self.text)


class FakeMCPRemote:
    def __init__(self):
        self._seq = itertools.count(1)
        self.access = {}  # access token -> {"identity", "scope", "valid"}
        self.refresh = {}  # refresh token -> identity
        self.codes = {}  # code -> pending authorization
        self.clients = {}
        self.tools = {
            "mgmt_a": ["odoo_record_retriever"],
            "mgmt_b": ["odoo_record_retriever", "b_only_report"],
        }
        self.partners = {
            "mgmt_a": [{"id": 11, "name": "Company A Contact"}],
            "mgmt_b": [{"id": 22, "name": "Company B Contact"}],
        }
        self.calls = []  # (identity, method, tool name)
        self.seen_tokens = []
        self.refresh_calls = 0
        self.revoked = []
        self.token_scope = "mcp:tools"
        self.refresh_error = None
        self.forced_status = None
        self.prm_resource = MCP_URL
        self.issuer = BASE

    # -- helpers for tests -------------------------------------------------

    def issue(self, identity, scope=None):
        n = next(self._seq)
        access, refresh = f"at-{identity}-{n}", f"rt-{identity}-{n}"
        self.access[access] = {
            "identity": identity,
            "scope": scope or self.token_scope,
            "valid": True,
        }
        self.refresh[refresh] = identity
        return access, refresh

    def authorize(self, authorize_url, identity):
        """What the remote login page does: return the redirect query."""
        query = {k: v[0] for k, v in parse_qs(urlparse(authorize_url).query).items()}
        code = f"code-{next(self._seq)}"
        self.codes[code] = {
            "identity": identity,
            "challenge": query["code_challenge"],
            "method": query["code_challenge_method"],
            "redirect_uri": query["redirect_uri"],
            "resource": query["resource"],
            "client_id": query["client_id"],
        }
        return {"code": code, "state": query["state"]}

    def invalidate(self, identity):
        for info in self.access.values():
            if info["identity"] == identity:
                info["valid"] = False

    # -- transport -----------------------------------------------------------

    def get(self, url, **kwargs):
        if url == f"{BASE}/.well-known/oauth-protected-resource/mcp":
            return FakeResponse(
                body={
                    "resource": self.prm_resource,
                    "authorization_servers": [self.issuer],
                    "scopes_supported": ["mcp:tools"],
                }
            )
        if url == f"{BASE}/.well-known/oauth-authorization-server":
            return FakeResponse(
                body={
                    "issuer": self.issuer,
                    "authorization_endpoint": f"{BASE}/oauth/authorize",
                    "token_endpoint": f"{BASE}/oauth/token",
                    "registration_endpoint": f"{BASE}/oauth/register",
                    "revocation_endpoint": f"{BASE}/oauth/revoke",
                    "code_challenge_methods_supported": ["S256"],
                }
            )
        return FakeResponse(404, text="not found")

    def post(self, url, json=None, data=None, headers=None, auth=None, **kwargs):
        headers = headers or {}
        if url == MCP_URL:
            return self._mcp(json or {}, headers)
        if url == f"{BASE}/oauth/token":
            return self._token(data or {})
        if url == f"{BASE}/oauth/register":
            client_id = f"client-{next(self._seq)}"
            self.clients[client_id] = json
            return FakeResponse(201, body={"client_id": client_id, **(json or {})})
        if url == f"{BASE}/oauth/revoke":
            self.revoked.append((data or {}).get("token"))
            token = (data or {}).get("token")
            if token in self.access:
                self.access[token]["valid"] = False
            self.refresh.pop(token, None)
            return FakeResponse(200, text="")
        return FakeResponse(404, text="not found")

    def _error(self, status, error, description=""):
        return FakeResponse(
            status, body={"error": error, "error_description": description}
        )

    def _token(self, data):
        grant = data.get("grant_type")
        if data.get("resource") != MCP_URL:
            return self._error(400, "invalid_target")
        if grant == "authorization_code":
            pending = self.codes.pop(data.get("code"), None)
            if not pending:
                return self._error(400, "invalid_grant", "unknown code")
            digest = sha256(data.get("code_verifier", "").encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if pending["method"] != "S256" or challenge != pending["challenge"]:
                return self._error(400, "invalid_grant", "PKCE mismatch")
            if data.get("redirect_uri") != pending["redirect_uri"]:
                return self._error(400, "invalid_grant", "redirect mismatch")
            access, refresh = self.issue(pending["identity"])
            return FakeResponse(
                body={
                    "access_token": access,
                    "refresh_token": refresh,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": self.token_scope,
                }
            )
        if grant == "refresh_token":
            self.refresh_calls += 1
            if self.refresh_error:
                return self._error(400, self.refresh_error)
            identity = self.refresh.pop(data.get("refresh_token"), None)
            if not identity:
                return self._error(400, "invalid_grant", "refresh token reused")
            access, refresh = self.issue(identity)
            return FakeResponse(
                body={
                    "access_token": access,
                    "refresh_token": refresh,
                    "expires_in": 3600,
                    "scope": self.token_scope,
                }
            )
        return self._error(400, "unsupported_grant_type")

    def _mcp(self, payload, headers):
        token = (headers.get("Authorization") or "").removeprefix("Bearer ")
        self.seen_tokens.append(token)
        info = self.access.get(token)
        if self.forced_status:
            status, www = self.forced_status
            return FakeResponse(
                status, text="denied", headers={"WWW-Authenticate": www}
            )
        if not info or not info["valid"]:
            return FakeResponse(
                401,
                text="unauthorized",
                headers={
                    "WWW-Authenticate": 'Bearer error="invalid_token", '
                    f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"'
                },
            )
        identity = info["identity"]
        method = payload.get("method")
        params = payload.get("params") or {}
        self.calls.append((identity, method, params.get("name")))
        response_headers = {"Mcp-Session-Id": f"session-{identity}"}
        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "serverInfo": {"name": "fake-mgmt", "version": "1"},
            }
        elif method == "notifications/initialized":
            return FakeResponse(202, text="", headers=response_headers)
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": name,
                        "description": f"{name} on the management server",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                    for name in self.tools[identity]
                ]
            }
        elif method == "tools/call":
            name = params.get("name")
            if name not in self.tools[identity]:
                result = {
                    "isError": True,
                    "content": [{"type": "text", "text": f"unknown tool {name}"}],
                }
            else:
                body = {
                    "identity": identity,
                    "tool": name,
                    "records": self.partners[identity],
                    "args": params.get("arguments"),
                }
                result = {"content": [{"type": "text", "text": json.dumps(body)}]}
        else:
            result = {}
        return FakeResponse(
            body={"jsonrpc": "2.0", "id": payload.get("id"), "result": result},
            headers=response_headers,
        )
