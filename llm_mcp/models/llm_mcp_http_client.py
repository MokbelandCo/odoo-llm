import ast
import json
import re
import threading
from urllib.parse import urlparse

import requests
from requests.exceptions import RequestException

from odoo.exceptions import UserError

from .llm_mcp_bus_manager import (
    MCP_CLIENT_INFO,
    MCP_CLIENT_PROTOCOL_VERSION,
)
from .llm_mcp_security import canonical_resource

DEFAULT_TIMEOUT = 30
MAX_MCP_TEXT_PARSE_BYTES = 512 * 1024
_AUTH_PARAM = re.compile(r'([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*("([^"]*)"|[^,\s]*)')


def _parse_mcp_text_payload(text_content):
    """Parse MCP text content as JSON, or bounded Python dict/list literal (legacy str(dict))."""
    if not isinstance(text_content, str):
        return {"result": text_content}
    cleaned = text_content.strip()
    if not cleaned:
        return {"result": text_content}
    if len(cleaned.encode("utf-8", errors="ignore")) <= MAX_MCP_TEXT_PARSE_BYTES:
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            pass
        if cleaned[0] in ("{", "[") and cleaned[-1] in ("}", "]"):
            try:
                parsed = ast.literal_eval(cleaned)
            except (ValueError, SyntaxError, MemoryError, RecursionError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return parsed
    return {"result": text_content}


class MCPAuthError(UserError):
    """The remote MCP server or its authorization server rejected a credential."""


class MCPOAuthError(UserError):
    """OAuth endpoint error. ``error`` holds the RFC 6749 error code, if any."""

    def __init__(self, message, error=None, status=None):
        super().__init__(message)
        self.error = error
        self.status = status


def parse_www_authenticate(header):
    """Auth-params of a ``WWW-Authenticate: Bearer ...`` header as a dict."""
    params = {}
    for match in _AUTH_PARAM.finditer(header or ""):
        key = match.group(1).lower()
        value = match.group(3) if match.group(3) is not None else match.group(2)
        params[key] = value
    return params


def _parse_www_authenticate_resource_metadata(header):
    return parse_www_authenticate(header).get("resource_metadata") or None


def _parse_json_or_sse(response):
    if response.status_code in (202, 204) or not (response.text or "").strip():
        return {}
    content_type = (response.headers.get("Content-Type") or "").lower()
    text = response.text or ""
    if "text/event-stream" in content_type:
        data_lines = []
        for line in text.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            raise UserError("Empty SSE response from MCP server")
        return json.loads(data_lines[-1])
    if not text:
        return {}
    return response.json()


class _MCPSessionState:
    """Protocol state of one MCP session (one connection + one identity)."""

    def __init__(self):
        self.initialized = False
        self.session_id = None
        self.protocol_version = None
        self.server_info = None
        self.request_counter = 0


class MCPHttpClient:
    """Streamable HTTP MCP client with optional OAuth 2.1.

    Session state (``Mcp-Session-Id``, negotiated protocol) is cached per
    connection *and identity*: the shared service identity of a server, or one
    per-user credential (user id, credential id and its token generation). Two
    Odoo users never share a remote MCP session, and reconnecting a user starts
    a fresh session.
    """

    _instances = {}
    _lock = threading.Lock()

    def __init__(self, env, server, credential=None):
        self.env = env
        self.server = server
        self.credential = credential
        self._access_token = None
        self._access_token_cipher = None
        token_generation = None
        if credential:
            snapshot = credential._read_committed_grant()
            if snapshot.get("exists"):
                token_generation = snapshot.get("token_generation")
        self.cache_key = self.cache_key_for(
            server.id, credential, token_generation=token_generation
        )
        with self._lock:
            state = self._instances.get(self.cache_key)
            if state is None:
                state = _MCPSessionState()
                self._instances[self.cache_key] = state
        self.state = state

    @staticmethod
    def cache_key_for(server_id, credential=None, token_generation=None):
        if credential:
            cred = credential.sudo()
            gen = (
                token_generation
                if token_generation is not None
                else cred.token_generation
            )
            return (
                "http",
                server_id,
                "user",
                cred.user_id.id,
                cred.id,
                gen,
            )
        return ("http", server_id, "shared")

    @classmethod
    def discard(cls, server_id):
        """Drop every cached session of a server (shared and all users)."""
        with cls._lock:
            for key in [k for k in cls._instances if k[1] == server_id]:
                cls._instances.pop(key, None)

    @classmethod
    def discard_user(cls, server_id, user_id):
        """Drop only ``user_id``'s cached sessions on a server."""
        with cls._lock:
            for key in [
                k
                for k in cls._instances
                if k[1] == server_id and k[2] == "user" and k[3] == user_id
            ]:
                cls._instances.pop(key, None)

    # Read-only views kept for callers that inspected the old singleton.
    @property
    def protocol_version(self):
        return self.state.protocol_version

    @property
    def server_info(self):
        return self.state.server_info

    @property
    def session_id(self):
        return self.state.session_id

    def _next_id(self):
        with self._lock:
            self.state.request_counter += 1
            return self.state.request_counter

    def _headers(self, access_token):
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Mcp-Protocol-Version": MCP_CLIENT_PROTOCOL_VERSION,
        }
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        if self.state.session_id:
            headers["Mcp-Session-Id"] = self.state.session_id
        return headers

    def _sync_session_generation(self):
        """Switch session state if credential token_generation changed (e.g. reprovision)."""
        if not self.credential:
            return
        snapshot = self.credential._read_committed_grant()
        if not snapshot.get("exists"):
            return
        self._access_token_cipher = snapshot.get("access_token_enc")
        new_key = self.cache_key_for(
            self.server.id,
            self.credential,
            token_generation=snapshot.get("token_generation"),
        )
        if new_key != self.cache_key:
            self.cache_key = new_key
            with self._lock:
                state = self._instances.get(new_key)
                if state is None:
                    state = _MCPSessionState()
                    self._instances[new_key] = state
            self.state = state

    def _post(self, payload, allow_auth_retry=True, allow_session_retry=True):
        server = self.server
        url = (server.url or "").strip()
        if not url:
            raise UserError("HTTP MCP server URL is required")
        if self._access_token is None:
            self._access_token = server._mcp_access_token(self.credential)
            self._sync_session_generation()
        access_token = self._access_token
        try:
            response = requests.post(
                url,
                json=payload,
                headers=self._headers(access_token),
                timeout=DEFAULT_TIMEOUT,
            )
        except RequestException as exc:
            raise UserError(f"MCP HTTP request failed: {exc}") from exc

        www_authenticate = response.headers.get("WWW-Authenticate")
        if response.status_code == 401:
            failed_cipher = self._access_token_cipher
            self._access_token = None
            if allow_auth_retry and server._mcp_can_refresh(self.credential):
                self._access_token = server._mcp_access_token(
                    self.credential,
                    force_refresh=True,
                    metadata_url=_parse_www_authenticate_resource_metadata(
                        www_authenticate
                    ),
                )
                self._sync_session_generation()
                return self._post(
                    payload,
                    allow_auth_retry=False,
                    allow_session_retry=allow_session_retry,
                )
            raise server._mcp_auth_failure(
                self.credential,
                401,
                www_authenticate,
                expected_access_cipher=failed_cipher,
            )
        if response.status_code == 403:
            raise server._mcp_auth_failure(
                self.credential,
                403,
                www_authenticate,
                expected_access_cipher=self._access_token_cipher,
            )
        if (
            response.status_code == 404
            and self.state.session_id
            and allow_session_retry
            and payload.get("method") != "initialize"
        ):
            # Streamable HTTP: 404 on a known session id means the server
            # dropped the session. Start a new one and replay once.
            self.state.initialized = False
            self.state.session_id = None
            self.initialize()
            return self._post(
                payload,
                allow_auth_retry=allow_auth_retry,
                allow_session_retry=False,
            )
        if response.status_code >= 400:
            raise UserError(
                f"MCP HTTP {response.status_code}: "
                f"{server._mcp_mask((response.text or '')[:500], access_token)}"
            )

        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            self.state.session_id = session_id
        return _parse_json_or_sse(response)

    def initialize(self):
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "initialize",
            "params": {
                "clientInfo": MCP_CLIENT_INFO,
                "protocolVersion": MCP_CLIENT_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
            },
        }
        body = self._post(payload)
        if "error" in body:
            raise UserError(body["error"].get("message") or "initialize failed")
        result = body.get("result") or {}
        self.state.protocol_version = result.get("protocolVersion")
        self.state.server_info = result.get("serverInfo")
        self.state.initialized = True
        self._post(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            },
        )
        return True

    def list_tools(self):
        if not self.state.initialized:
            self.initialize()
        body = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/list",
                "params": {},
            },
        )
        if "error" in body:
            raise UserError(body["error"].get("message") or "tools/list failed")
        result = body.get("result") or {}
        return result.get("tools") or []

    def call_tool(self, tool_name, arguments):
        if not self.state.initialized:
            self.initialize()
        body = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments or {}},
            },
        )
        if "error" in body:
            return {"error": body["error"].get("message") or "tools/call failed"}
        result = body.get("result") or {}
        if result.get("isError"):
            error_content = ""
            for content_item in result.get("content") or []:
                if content_item.get("type") == "text":
                    error_content += content_item.get("text", "")
            return {"error": error_content or "Tool execution failed"}
        if isinstance(result.get("structuredContent"), (dict, list)):
            return result["structuredContent"]
        content_result = {}
        for content_item in result.get("content") or []:
            if content_item.get("type") == "text":
                text_content = content_item.get("text", "")
                content_result = _parse_mcp_text_payload(text_content)
        return content_result


def _get_json(url):
    response = requests.get(
        url, timeout=DEFAULT_TIMEOUT, headers={"Accept": "application/json"}
    )
    if response.status_code == 200:
        return response.json()
    return None


def discover_protected_resource_metadata(resource_url, metadata_url=None):
    """RFC 9728 metadata. Its ``resource`` must be the canonical MCP URL."""
    urls = []
    if metadata_url:
        urls.append(metadata_url)
    parsed = urlparse(resource_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path:
        urls.append(f"{origin}/.well-known/oauth-protected-resource{path}")
    urls.append(f"{origin}/.well-known/oauth-protected-resource")
    last_error = None
    for url in urls:
        try:
            metadata = _get_json(url)
        except (RequestException, ValueError) as exc:
            last_error = exc
            continue
        if metadata is None:
            continue
        advertised = metadata.get("resource")
        if advertised and canonical_resource(advertised) != canonical_resource(
            resource_url
        ):
            raise UserError(
                f"Protected resource metadata is for {advertised}, "
                f"not {canonical_resource(resource_url)}."
            )
        return metadata
    raise UserError(
        f"Could not fetch OAuth protected resource metadata for {resource_url}: {last_error}"
    )


def discover_authorization_server_metadata(issuer):
    """RFC 8414 metadata. Its ``issuer`` must equal the advertised issuer."""
    issuer = issuer.rstrip("/")
    parsed = urlparse(issuer)
    path = parsed.path.rstrip("/")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    urls = []
    if path:
        urls.append(f"{origin}/.well-known/oauth-authorization-server{path}")
    urls.append(f"{issuer}/.well-known/oauth-authorization-server")
    last_error = None
    for url in urls:
        try:
            metadata = _get_json(url)
        except (RequestException, ValueError) as exc:
            last_error = exc
            continue
        if metadata is None:
            continue
        if (metadata.get("issuer") or "").rstrip("/") != issuer:
            raise UserError(
                f"Authorization server metadata issuer {metadata.get('issuer')!r} "
                f"does not match the advertised issuer {issuer!r}."
            )
        return metadata
    raise UserError(f"Could not fetch authorization server metadata: {last_error}")


def _oauth_error_from_response(response, label):
    error = description = None
    try:
        body = response.json()
        error = body.get("error")
        description = body.get("error_description")
    except ValueError:
        description = (response.text or "")[:300]
    message = f"{label} {response.status_code}: {error or 'error'}"
    if description:
        message += f" ({description})"
    return MCPOAuthError(message, error=error, status=response.status_code)


def request_oauth_token(token_endpoint, data, client_id=None, client_secret=None):
    auth = None
    if client_id and client_secret:
        auth = (client_id, client_secret)
    try:
        response = requests.post(
            token_endpoint,
            data=data,
            auth=auth,
            headers={"Accept": "application/json"},
            timeout=DEFAULT_TIMEOUT,
        )
    except RequestException as exc:
        raise UserError(f"OAuth token request failed: {exc}") from exc
    if response.status_code >= 400:
        raise _oauth_error_from_response(response, "OAuth token error")
    return response.json()


def register_oauth_client(registration_endpoint, metadata):
    """RFC 7591 dynamic client registration."""
    try:
        response = requests.post(
            registration_endpoint,
            json=metadata,
            headers={"Accept": "application/json"},
            timeout=DEFAULT_TIMEOUT,
        )
    except RequestException as exc:
        raise UserError(f"OAuth client registration failed: {exc}") from exc
    if response.status_code >= 400:
        raise _oauth_error_from_response(response, "OAuth client registration error")
    return response.json()


def revoke_oauth_token(
    revocation_endpoint, token, token_type_hint, client_id=None, client_secret=None
):
    """RFC 7009 revocation. Best effort: returns False instead of raising."""
    if not revocation_endpoint or not token:
        return False
    data = {"token": token, "token_type_hint": token_type_hint}
    auth = None
    if client_id and client_secret:
        auth = (client_id, client_secret)
    elif client_id:
        data["client_id"] = client_id
    try:
        response = requests.post(
            revocation_endpoint, data=data, auth=auth, timeout=DEFAULT_TIMEOUT
        )
    except RequestException:
        return False
    return response.status_code < 400
