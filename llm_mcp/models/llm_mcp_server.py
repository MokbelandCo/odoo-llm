import json
import logging
from datetime import timedelta
from urllib.parse import urlencode, urlparse

from markupsafe import escape

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .llm_mcp_bus_manager import MCPBusManager
from .llm_mcp_http_client import (
    MCPAuthError,
    MCPHttpClient,
    discover_authorization_server_metadata,
    discover_protected_resource_metadata,
    parse_www_authenticate,
    register_oauth_client,
    request_oauth_token,
)
from .llm_mcp_security import (
    ACTOR_CONTEXT_KEY,
    canonical_resource,
    is_secure_url,
    mask_secrets,
    resolve_actor_uid,
    sign_actor,
)

_logger = logging.getLogger(__name__)

OAUTH_CALLBACK_PATH = "/mcp/client/oauth/callback"
MAX_TOOL_NAME = 64


def _request_session():
    from odoo.http import request

    if not request:
        return None
    return getattr(request, "session", None)


class LLMMCPServer(models.Model):
    _name = "llm.mcp.server"
    _description = "LLM MCP Server (Client Connection)"
    _inherit = ["mail.thread"]

    name = fields.Char(required=True, tracking=True)
    transport = fields.Selection(
        [
            ("internal", "Internal"),
            ("stdio", "Standard IO"),
            ("http", "Streamable HTTP"),
        ],
        string="Transport Type",
        default="stdio",
        required=True,
        tracking=True,
    )

    command = fields.Char(
        string="Command",
        help="Command to execute when transport is stdio",
        tracking=True,
    )
    args = fields.Char(
        string="Arguments",
        help="Command line arguments for the command",
        tracking=True,
    )
    url = fields.Char(
        string="Server URL",
        help="Streamable HTTP MCP endpoint (for example https://example.com/mcp)",
        tracking=True,
    )
    auth_scope = fields.Selection(
        [
            ("shared", "Shared for all authorized Odoo users"),
            ("per_user", "Per user"),
        ],
        string="Connection Identity",
        default="shared",
        required=True,
        tracking=True,
        help="Shared: every Odoo user who can use these tools calls the server as "
        "the one identity configured here (bearer token or OAuth grant). "
        "Per user: each Odoo user connects their own external account, and every "
        "call is made as the user who started the chat. Users who have not "
        "connected cannot use the server's tools.",
    )
    auth_type = fields.Selection(
        [
            ("none", "None"),
            ("bearer", "Static Bearer Token"),
            ("oauth", "OAuth 2.1"),
        ],
        string="Authentication",
        default="none",
        required=True,
        tracking=True,
    )
    bearer_token = fields.Char(string="Bearer Token", groups="base.group_system")
    oauth_grant_type = fields.Selection(
        [
            ("client_credentials", "Client Credentials"),
            ("authorization_code", "Authorization Code + PKCE"),
        ],
        default="client_credentials",
    )
    oauth_client_id = fields.Char()
    oauth_client_secret = fields.Char(groups="base.group_system")
    oauth_scope = fields.Char(default="mcp:tools")
    oauth_access_token = fields.Char(groups="base.group_system")
    oauth_refresh_token = fields.Char(groups="base.group_system")
    oauth_token_expiry = fields.Datetime()
    # Unused since authorization requests moved to llm.mcp.oauth.state; kept
    # so existing databases keep their columns until a later cleanup.
    oauth_code_verifier = fields.Char(groups="base.group_system")
    oauth_state = fields.Char(groups="base.group_system")
    oauth_issuer = fields.Char(readonly=True)
    oauth_authorization_endpoint = fields.Char(readonly=True)
    oauth_token_endpoint = fields.Char(readonly=True)
    oauth_revocation_endpoint = fields.Char(readonly=True)
    oauth_client_registered = fields.Boolean(
        string="Dynamically Registered Client",
        readonly=True,
        help="The client ID was obtained with RFC 7591 dynamic registration.",
    )
    oauth_client_registered_issuer = fields.Char(readonly=True)
    oauth_client_registered_redirect_uri = fields.Char(readonly=True)
    tool_name_prefix = fields.Char(
        help="Optional prefix for imported tool names (for example 'mh' imports "
        "remote 'odoo_record_retriever' as 'mh_odoo_record_retriever'). Tool "
        "names are unique in Odoo, so a remote tool whose name is already used "
        "locally is imported as 'mcp<id>_<name>' when no prefix is set.",
    )

    tool_ids = fields.One2many("llm.tool", "mcp_server_id", string="MCP Tools")
    credential_ids = fields.One2many(
        "llm.mcp.user.credential",
        "server_id",
        string="User Connections",
        readonly=True,
    )

    is_connected = fields.Boolean(string="Connected", default=False, tracking=True)
    is_active = fields.Boolean(string="Active", default=True, tracking=True)

    protocol_version = fields.Char(string="Protocol Version", readonly=True)
    server_info = fields.Char(string="Server Info", readonly=True)

    user_connection_state = fields.Selection(
        [
            ("not_applicable", "Not applicable"),
            ("not_connected", "Not connected"),
            ("connected", "Connected"),
            ("expired", "Expired - reconnect"),
            ("error", "Error - reconnect"),
        ],
        string="My Connection",
        compute="_compute_user_connection",
    )
    user_connection_kind = fields.Selection(
        [("oauth", "OAuth 2.1"), ("bearer", "Personal bearer token")],
        string="My Credential Type",
        compute="_compute_user_connection",
    )
    user_connection_expiry = fields.Datetime(
        string="My Token Expiry", compute="_compute_user_connection"
    )
    user_connection_error = fields.Char(
        string="My Connection Message", compute="_compute_user_connection"
    )
    user_tool_count = fields.Integer(
        string="My Tools", compute="_compute_user_connection"
    )

    @api.depends("auth_scope")
    @api.depends_context("uid")
    def _compute_user_connection(self):
        creds = (
            self.env["llm.mcp.user.credential"]
            .sudo()
            .search([("server_id", "in", self.ids), ("user_id", "=", self.env.uid)])
        )
        by_server = {cred.server_id.id: cred for cred in creds}
        for server in self:
            cred = by_server.get(server.id)
            if server.auth_scope != "per_user":
                state = "not_applicable"
            else:
                state = cred.state if cred else "not_connected"
            server.user_connection_state = state
            server.user_connection_kind = cred.auth_kind if cred else False
            server.user_connection_expiry = cred.token_expiry if cred else False
            server.user_connection_error = cred.last_error if cred else False
            server.user_tool_count = len(cred.tool_ids) if cred else 0

    @api.constrains("transport", "command", "url")
    def _check_command(self):
        for server in self:
            if server.transport == "stdio" and not server.command:
                raise ValidationError(
                    _("Command is required for Standard IO transport")
                )
            if server.transport == "http" and not server.url:
                raise ValidationError(_("Server URL is required for HTTP transport"))

    @api.constrains("auth_scope", "transport", "auth_type", "oauth_grant_type")
    def _check_auth_scope(self):
        for server in self:
            if server.auth_scope != "per_user":
                continue
            if server.transport != "http":
                raise ValidationError(
                    _("Per user connections require the Streamable HTTP transport.")
                )
            if server.auth_type == "none":
                raise ValidationError(
                    _("Per user connections need OAuth or personal bearer tokens.")
                )
            if (
                server.auth_type == "oauth"
                and server.oauth_grant_type != "authorization_code"
            ):
                raise ValidationError(
                    _(
                        "Client credentials authenticate a service, not a person. "
                        "Use Authorization Code + PKCE for per user connections, "
                        "or keep client credentials in Shared mode."
                    )
                )

    def write(self, vals):
        url_changed = "url" in vals
        res = super().write(vals)
        if {"auth_scope", "url", "auth_type", "oauth_client_id", "bearer_token"} & set(
            vals
        ):
            for server in self:
                MCPHttpClient.discard(server.id)
        if url_changed:
            # Per-user tokens are audience-bound to the old resource URL.
            creds = (
                self.env["llm.mcp.user.credential"]
                .sudo()
                .search([("server_id", "in", self.ids), ("auth_kind", "=", "oauth")])
            )
            creds._set_needs_reconnect("expired", _("The MCP server URL changed."))
        return res

    # ------------------------------------------------------------------
    # Clients and identities
    # ------------------------------------------------------------------

    def _get_manager(self):
        """Get a manager instance for this server"""
        if self.transport != "stdio":
            return None

        try:
            return MCPBusManager(self.env, self.id, self.command, self.args)
        except Exception as e:
            error_msg = f"Failed to get manager for server {self.name}: {e!s}"
            _logger.error(error_msg)
            raise UserError(error_msg) from e

    def _get_http_client(self, credential=None):
        self.ensure_one()
        if self.auth_scope == "per_user" and not credential:
            raise MCPAuthError(
                _("Per user MCP connections need the calling user's credential.")
            )
        return MCPHttpClient(self.env, self, credential=credential)

    def _mcp_mask(self, text, *extra_secrets):
        server = self.sudo()
        return mask_secrets(
            text,
            server.bearer_token,
            server.oauth_access_token,
            server.oauth_refresh_token,
            server.oauth_client_secret,
            *extra_secrets,
        )

    def _mcp_access_token(
        self, credential=None, force_refresh=False, metadata_url=None
    ):
        """Bearer token for one call (private).

        Per user: only ``credential``'s token, never the shared one.
        Shared: the server's configured bearer token or OAuth grant.
        """
        self.ensure_one()
        if self.auth_scope == "per_user":
            if not credential:
                raise MCPAuthError(self._not_connected_message())
            return credential._get_access_token(force_refresh=force_refresh)
        server = self.sudo()
        if server.auth_type == "bearer":
            return server.bearer_token
        if server.auth_type == "oauth":
            if (
                not force_refresh
                and server.oauth_access_token
                and (
                    not server.oauth_token_expiry
                    or server.oauth_token_expiry > fields.Datetime.now()
                )
            ):
                return server.oauth_access_token
            server._refresh_oauth_token(metadata_url=metadata_url)
            return server.oauth_access_token
        return None

    def _mcp_can_refresh(self, credential=None):
        self.ensure_one()
        if self.auth_scope == "per_user":
            return bool(
                credential
                and credential.sudo().auth_kind == "oauth"
                and credential.sudo().refresh_token_enc
            )
        return self.auth_type == "oauth"

    def _mcp_auth_failure(self, credential, status, www_authenticate):
        """MCPAuthError with reconnect guidance for a 401/403 (private)."""
        self.ensure_one()
        params = parse_www_authenticate(www_authenticate)
        error = params.get("error")
        if status == 403 and error == "insufficient_scope":
            needed = params.get("scope") or self.oauth_scope or ""
            reason = _(
                'The MCP server "%(server)s" needs scope(s) %(scope)s that this '
                "credential was not granted."
            ) % {"server": self.name, "scope": needed}
            state = "error"
        elif status == 403:
            reason = _(
                'The MCP server "%(server)s" refused this request for the '
                "connected external account (HTTP 403). That account may not have "
                "access to this tool or record."
            ) % {"server": self.name}
            state = None
        else:
            reason = _(
                'The MCP server "%(server)s" rejected the credential (HTTP 401: '
                "expired, revoked or invalid)."
            ) % {"server": self.name}
            state = "expired"
        if self.auth_scope != "per_user":
            return MCPAuthError(
                reason + " " + _("An administrator must update the shared credential.")
            )
        if credential and state:
            credential._mark_rejected(state, reason)
        return MCPAuthError(
            reason + " " + _("Reconnect your account from LLM > My MCP Connections.")
            if state
            else reason
        )

    def _not_connected_message(self):
        return (
            _(
                'You have not connected your account to the MCP server "%s". '
                "Open LLM > My MCP Connections and click Connect. Per user "
                "connections never fall back to a shared credential."
            )
            % self.name
        )

    @api.model
    def _mcp_actor_context(self, uid=None):
        """Context that carries a proven actor to deferred execution (private).

        Without ``uid``, the current call's proven actor is used. Pass the
        result to ``with_context()`` before handing work to a worker, cron or
        queue job; it expires after ``llm_mcp.actor_token_ttl`` seconds.
        """
        uid = uid or resolve_actor_uid(self.env)
        if not uid:
            return {}
        return {ACTOR_CONTEXT_KEY: sign_actor(self.env, uid)}

    def _get_mcp_actor(self):
        """The tenant user who initiated this call. Fails closed (private)."""
        uid = resolve_actor_uid(self.env)
        user = self.env["res.users"].sudo().browse(uid).exists() if uid else None
        if not user or not user.active or user.share:
            raise MCPAuthError(
                _(
                    'The MCP server "%s" authenticates each Odoo user separately, '
                    "and the user who started this request could not be verified. "
                    "The call was blocked."
                )
                % self.name
            )
        return user

    def _get_user_credential(self, user):
        self.ensure_one()
        cred = (
            self.env["llm.mcp.user.credential"]
            .sudo()
            .search([("server_id", "=", self.id), ("user_id", "=", user.id)], limit=1)
        )
        if not cred:
            raise MCPAuthError(self._not_connected_message())
        if cred.state != "connected":
            raise MCPAuthError(cred._reconnect_message())
        return cred

    # ------------------------------------------------------------------
    # OAuth (shared service identity)
    # ------------------------------------------------------------------

    def _canonical_resource(self):
        self.ensure_one()
        return canonical_resource(self.url)

    def _store_token_response(self, payload):
        self.ensure_one()
        expires = False
        if payload.get("expires_in"):
            expires = fields.Datetime.now() + timedelta(
                seconds=int(payload["expires_in"])
            )
        server = self.sudo()
        server.write(
            {
                "oauth_access_token": payload.get("access_token"),
                "oauth_refresh_token": payload.get("refresh_token")
                or server.oauth_refresh_token,
                "oauth_token_expiry": expires,
            }
        )

    def _discover_oauth_metadata(self, metadata_url=None):
        """Protected-resource and authorization-server metadata, validated.

        Checks RFC 9728 ``resource``, RFC 8414 ``issuer`` and HTTPS (plain HTTP
        is accepted only for loopback test fixtures).
        """
        self.ensure_one()
        resource_url = self._canonical_resource()
        if not is_secure_url(resource_url):
            raise UserError(_("OAuth MCP servers must use HTTPS."))
        prm = discover_protected_resource_metadata(
            resource_url, metadata_url=metadata_url
        )
        issuers = prm.get("authorization_servers") or []
        if not issuers:
            raise UserError(
                _("Protected resource metadata did not list an authorization server.")
            )
        issuer = issuers[0]
        if not is_secure_url(issuer):
            raise UserError(_("The authorization server issuer must use HTTPS."))
        as_meta = discover_authorization_server_metadata(issuer)
        for key in ("authorization_endpoint", "token_endpoint", "revocation_endpoint"):
            if as_meta.get(key) and not is_secure_url(as_meta[key]):
                raise UserError(_("The authorization server %s must use HTTPS.") % key)
        return prm, issuer, as_meta

    def _discover_oauth_endpoints(self, metadata_url=None):
        self.ensure_one()
        __, issuer, as_meta = self._discover_oauth_metadata(metadata_url=metadata_url)
        self.sudo().write(
            {
                "oauth_issuer": issuer,
                "oauth_authorization_endpoint": as_meta.get("authorization_endpoint"),
                "oauth_token_endpoint": as_meta.get("token_endpoint"),
                "oauth_revocation_endpoint": as_meta.get("revocation_endpoint"),
            }
        )
        return as_meta

    def _refresh_oauth_token(self, metadata_url=None):
        self.ensure_one()
        if self.auth_type != "oauth":
            return
        server = self.sudo()
        if not server.oauth_token_endpoint:
            server._discover_oauth_endpoints(metadata_url=metadata_url)
        resource = server._canonical_resource()
        if server.oauth_refresh_token:
            payload = request_oauth_token(
                server.oauth_token_endpoint,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": server.oauth_refresh_token,
                    "resource": resource,
                    "client_id": server.oauth_client_id or "",
                },
                client_id=server.oauth_client_id,
                client_secret=server.oauth_client_secret,
            )
            server._store_token_response(payload)
            return
        if server.oauth_grant_type == "client_credentials":
            if not server.oauth_client_id or not server.oauth_client_secret:
                raise UserError(
                    _("OAuth client ID and secret are required for client credentials.")
                )
            payload = request_oauth_token(
                server.oauth_token_endpoint,
                {
                    "grant_type": "client_credentials",
                    "resource": resource,
                    "scope": server.oauth_scope or "mcp:tools",
                    "client_id": server.oauth_client_id,
                    "client_secret": server.oauth_client_secret,
                },
                client_id=server.oauth_client_id,
                client_secret=server.oauth_client_secret,
            )
            server._store_token_response(payload)
            return
        raise UserError(
            _(
                "No OAuth token is stored. Use Authorize to complete the authorization code flow."
            )
        )

    def _oauth_refresh_request(self, refresh_token):
        """Token endpoint call for a per-user refresh (private, no writes)."""
        self.ensure_one()
        server = self.sudo()
        token_endpoint = server.oauth_token_endpoint
        if not token_endpoint:
            __, __, as_meta = server._discover_oauth_metadata()
            token_endpoint = as_meta.get("token_endpoint")
        return request_oauth_token(
            token_endpoint,
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "resource": server._canonical_resource(),
                "client_id": server.oauth_client_id or "",
            },
            client_id=server.oauth_client_id,
            client_secret=server.oauth_client_secret,
        )

    # ------------------------------------------------------------------
    # OAuth authorization code + PKCE (shared or per user)
    # ------------------------------------------------------------------

    def _oauth_redirect_uri(self):
        base_url = (
            self.env["ir.config_parameter"].sudo().get_param("web.base.url") or ""
        ).rstrip("/")
        return f"{base_url}{OAUTH_CALLBACK_PATH}"

    def _ensure_oauth_client(self, as_meta, issuer, redirect_uri, scope):
        """Client ID for this connection, registering one (RFC 7591) if needed."""
        self.ensure_one()
        server = self.sudo()
        registered_elsewhere = server.oauth_client_registered and (
            server.oauth_client_registered_issuer != issuer
            or server.oauth_client_registered_redirect_uri != redirect_uri
        )
        if server.oauth_client_id and not registered_elsewhere:
            return server.oauth_client_id
        if not as_meta.get("registration_endpoint"):
            raise UserError(
                _(
                    "Set an OAuth client ID: the authorization server does not "
                    "support dynamic client registration."
                )
            )
        self.env.cr.execute(
            "SELECT id FROM llm_mcp_server WHERE id = %s FOR UPDATE", [server.id]
        )
        server.invalidate_recordset()
        if server.oauth_client_id and not (
            server.oauth_client_registered
            and (
                server.oauth_client_registered_issuer != issuer
                or server.oauth_client_registered_redirect_uri != redirect_uri
            )
        ):
            return server.oauth_client_id
        registration = register_oauth_client(
            as_meta["registration_endpoint"],
            {
                "client_name": f"Odoo {self.env.cr.dbname} MCP client ({server.name})",
                "redirect_uris": [redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": scope,
            },
        )
        if not registration.get("client_id"):
            raise UserError(_("Dynamic client registration returned no client ID."))
        server.write(
            {
                "oauth_client_id": registration["client_id"],
                "oauth_client_secret": registration.get("client_secret") or False,
                "oauth_client_registered": True,
                "oauth_client_registered_issuer": issuer,
                "oauth_client_registered_redirect_uri": redirect_uri,
            }
        )
        return registration["client_id"]

    def _start_oauth_authorization(self, mode, session, user=None):
        """Create a bound authorization request and return the redirect action."""
        self.ensure_one()
        user = user or self.env.user
        server = self.sudo()
        if server.transport != "http" or server.auth_type != "oauth":
            raise UserError(
                _("OAuth authorization is only available for HTTP OAuth clients.")
            )
        if server.oauth_grant_type != "authorization_code":
            raise UserError(_("Set the grant type to Authorization Code + PKCE first."))
        if session is None:
            raise UserError(
                _("Start the authorization from the Odoo web client while logged in.")
            )
        prm, issuer, as_meta = server._discover_oauth_metadata()
        if not as_meta.get("authorization_endpoint") or not as_meta.get(
            "token_endpoint"
        ):
            raise UserError(
                _("The authorization server did not advertise its endpoints.")
            )
        methods = as_meta.get("code_challenge_methods_supported")
        if methods and "S256" not in methods:
            raise UserError(_("The authorization server does not support PKCE S256."))
        scope = server.oauth_scope or " ".join(prm.get("scopes_supported") or [])
        redirect_uri = server._oauth_redirect_uri()
        client_id = server._ensure_oauth_client(as_meta, issuer, redirect_uri, scope)
        server.write(
            {
                "oauth_issuer": issuer,
                "oauth_authorization_endpoint": as_meta["authorization_endpoint"],
                "oauth_token_endpoint": as_meta["token_endpoint"],
                "oauth_revocation_endpoint": as_meta.get("revocation_endpoint"),
            }
        )
        resource = canonical_resource(prm.get("resource") or server.url)
        state, challenge = self.env["llm.mcp.oauth.state"]._start(
            server,
            user,
            mode,
            session,
            {
                "redirect_uri": redirect_uri,
                "resource": resource,
                "client_id": client_id,
                "token_endpoint": as_meta["token_endpoint"],
            },
        )
        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": resource,
        }
        url = as_meta["authorization_endpoint"]
        separator = "&" if urlparse(url).query else "?"
        return {
            "type": "ir.actions.act_url",
            "url": f"{url}{separator}{urlencode(query)}",
            "target": "self",
        }

    def _form_url(self, mode):
        self.ensure_one()
        action = (
            "llm_mcp.action_llm_mcp_user_connections"
            if mode == "per_user"
            else "llm_mcp.action_llm_mcp_server"
        )
        return f"/web#id={self.id}&model=llm.mcp.server&view_type=form&action={action}"

    @api.model
    def _oauth_callback(self, params, session):
        """Finish an authorization code flow (private; called by the controller).

        Returns ``{"status": "connected"|"rejected", "redirect": url, "message"}``.
        Never raises after the state is consumed, so the single-use mark commits.
        """
        auth_request, verifier, error = self.env["llm.mcp.oauth.state"]._consume(
            params.get("state"), session, self.env.uid
        )
        if error:
            redirect = (
                auth_request.server_id._form_url(auth_request.mode)
                if auth_request
                else "/web"
            )
            return {"status": "rejected", "redirect": redirect, "message": error}
        server = auth_request.server_id.sudo()
        user = auth_request.user_id
        redirect = server._form_url(auth_request.mode)
        Credential = self.env["llm.mcp.user.credential"]

        def reject(message):
            message = server._mcp_mask(message)
            if auth_request.mode == "per_user":
                Credential._record_connect_error(server, user, message)
            else:
                server.message_post(body=escape(message))
            return {"status": "rejected", "redirect": redirect, "message": message}

        if params.get("error"):
            return reject(
                _("Authorization was not granted: %(error)s %(description)s")
                % {
                    "error": params.get("error"),
                    "description": params.get("error_description") or "",
                }
            )
        if not params.get("code"):
            return reject(_("The authorization response has no code."))
        if auth_request.mode == "shared" and not user._is_system():
            return reject(_("Only administrators can authorize a shared connection."))
        try:
            payload = request_oauth_token(
                auth_request.token_endpoint,
                {
                    "grant_type": "authorization_code",
                    "code": params["code"],
                    "redirect_uri": auth_request.redirect_uri,
                    "code_verifier": verifier,
                    "resource": auth_request.resource,
                    "client_id": auth_request.client_id or "",
                },
                client_id=auth_request.client_id,
                client_secret=server.oauth_client_secret,
            )
        except UserError as exc:
            return reject(str(exc))
        if not payload.get("access_token"):
            return reject(_("The token endpoint returned no access token."))

        if auth_request.mode == "shared":
            server._store_token_response(payload)
            MCPHttpClient.discard(server.id)
            return {"status": "connected", "redirect": redirect, "message": ""}

        cred = Credential._store_grant(server, user, "oauth", payload)
        if cred.state == "connected":
            try:
                server._refresh_user_tools(cred)
            except Exception as exc:  # noqa: BLE001 - shown to the user, not raised
                cred.last_error = server._mcp_mask(str(exc))
        return {"status": "connected", "redirect": redirect, "message": ""}

    # ------------------------------------------------------------------
    # Buttons
    # ------------------------------------------------------------------

    def action_oauth_authorize(self):
        """Start the OAuth authorization code + PKCE flow in the browser."""
        self.ensure_one()
        if self.auth_scope == "per_user":
            return self.action_user_connect()
        if not self.env.user._is_system():
            raise AccessError(
                _("Only administrators can authorize a shared connection.")
            )
        return self._start_oauth_authorization("shared", _request_session())

    def action_user_connect(self):
        """Connect (or reconnect) the current user's own account."""
        self.ensure_one()
        if self.auth_scope != "per_user":
            raise UserError(_("This MCP connection uses one shared identity."))
        if not self.is_active:
            raise UserError(_("This MCP connection is not active."))
        if self.env.user.share:
            raise AccessError(_("Only internal users can connect MCP accounts."))
        if self.auth_type == "bearer":
            return {
                "type": "ir.actions.act_window",
                "name": _("Personal Bearer Token"),
                "res_model": "llm.mcp.user.bearer.wizard",
                "view_mode": "form",
                "target": "new",
                "context": {"default_server_id": self.id},
            }
        return self._start_oauth_authorization("per_user", _request_session())

    def action_user_disconnect(self):
        """Revoke the current user's own grant on this connection."""
        self.ensure_one()
        cred = (
            self.env["llm.mcp.user.credential"]
            .sudo()
            .search(
                [("server_id", "=", self.id), ("user_id", "=", self.env.uid)], limit=1
            )
        )
        if cred:
            cred._revoke()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Disconnected"),
                "message": _("Your account was disconnected from %s.") % self.name,
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    def action_user_refresh_tools(self):
        """Re-list the tools available to the current user's account."""
        self.ensure_one()
        tools = self.list_tools()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Tools refreshed"),
                "message": _("%d tool(s) available to your account.") % len(tools),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start_server(self):
        """Start the server and connect to it"""
        self.ensure_one()
        if self.auth_scope == "per_user":
            self.list_tools()
            return True
        if self.is_connected:
            return True

        if self.transport == "stdio":
            return self._start_stdio_server()
        if self.transport == "http":
            return self._start_http_server()
        if self.transport == "internal":
            self.is_connected = True
            return True

    def _start_stdio_server(self):
        try:
            manager = self._get_manager()
            if not manager:
                raise UserError(f"Failed to create manager for server {self.name}")
            if not manager._start_process():
                raise UserError(f"Failed to start process for server {self.name}")
            if not manager._initialized and not manager._initialize_mcp():
                raise UserError(
                    f"Failed to initialize MCP protocol for server {self.name}"
                )
            tools = manager.list_tools()
            if tools is None:
                raise UserError(f"Failed to retrieve tools from server {self.name}")

            self.is_connected = True
            self._update_tools(tools)
            if getattr(manager, "protocol_version", None):
                self.protocol_version = manager.protocol_version
            if getattr(manager, "server_info", None):
                self.server_info = json.dumps(manager.server_info or {})
            return True
        except Exception as e:
            MCPBusManager.discard(self.id)
            error_msg = f"Failed to start MCP server {self.name}: {e!s}"
            _logger.error(error_msg)
            raise UserError(error_msg) from e

    def _start_http_server(self):
        try:
            server = self.sudo()
            if server.auth_type == "oauth" and not server.oauth_access_token:
                server._refresh_oauth_token()
            client = self._get_http_client()
            if not client.initialize():
                raise UserError(f"Failed to initialize MCP HTTP server {self.name}")
            tools = client.list_tools()
            self.is_connected = True
            self._update_tools(tools)
            if client.protocol_version:
                self.protocol_version = client.protocol_version
            if client.server_info:
                self.server_info = json.dumps(client.server_info or {})
            return True
        except Exception as e:
            MCPHttpClient.discard(self.id)
            error_msg = (
                f"Failed to start MCP HTTP server {self.name}: {self._mcp_mask(str(e))}"
            )
            _logger.error(error_msg)
            raise UserError(error_msg) from e

    def stop_server(self):
        """Stop the server and disconnect from it"""
        self.ensure_one()
        if self.auth_scope == "per_user":
            MCPHttpClient.discard_user(self.id, self.env.uid)
            return True
        if not self.is_connected and self.transport != "stdio":
            return True

        if self.transport == "stdio":
            try:
                MCPBusManager.discard(self.id)
            except Exception as e:
                error_msg = f"Error stopping MCP server {self.name}: {e!s}"
                _logger.error(error_msg)
        elif self.transport == "http":
            MCPHttpClient.discard(self.id)

        self.is_connected = False
        return True

    def unlink(self):
        for server in self:
            try:
                MCPBusManager.discard(server.id)
                MCPHttpClient.discard(server.id)
            except Exception:
                _logger.exception(
                    "Failed to stop MCP process while unlinking server %s", server.id
                )
        return super().unlink()

    # ------------------------------------------------------------------
    # Tools
    # ------------------------------------------------------------------

    def list_tools(self):
        """Fetch and update tools from the MCP server"""
        self.ensure_one()

        if self.auth_scope == "per_user":
            cred = self._get_user_credential(self._get_mcp_actor())
            try:
                self._refresh_user_tools(cred)
            except Exception as e:
                raise UserError(
                    f"Error listing tools from HTTP server {self.name}: "
                    f"{self._mcp_mask(str(e))}"
                ) from e
            return cred.tool_ids

        if not self.is_connected:
            try:
                if not self.start_server():
                    raise UserError(f"Could not connect to MCP server {self.name}")
            except Exception as e:
                raise UserError(
                    f"Could not connect to MCP server {self.name}: {e!s}"
                ) from e

        if self.transport == "stdio":
            try:
                manager = self._get_manager()
                if not manager:
                    raise UserError(f"Could not connect to MCP server {self.name}")

                tools = manager.list_tools()
                if tools is None:
                    raise UserError(
                        f"Failed to fetch tools from MCP server {self.name}"
                    )

                self._update_tools(tools)
                return self.tool_ids
            except Exception as e:
                error_msg = f"Error listing tools from server {self.name}: {e!s}"
                _logger.error(error_msg)
                raise UserError(error_msg) from e
        elif self.transport == "http":
            try:
                client = self._get_http_client()
                tools = client.list_tools()
                self._update_tools(tools)
                return self.tool_ids
            except Exception as e:
                error_msg = (
                    f"Error listing tools from HTTP server {self.name}: "
                    f"{self._mcp_mask(str(e))}"
                )
                _logger.error(error_msg)
                raise UserError(error_msg) from e
        elif self.transport == "internal":
            return self.tool_ids

    def _refresh_user_tools(self, credential):
        """tools/list as ``credential``'s identity, and record what it may use."""
        self.ensure_one()
        tools = self._get_http_client(credential).list_tools()
        self._update_tools(tools, credential=credential)
        return credential.sudo().tool_ids

    def _local_tool_name(self, remote_name):
        """Unique llm.tool name for a remote tool of this server."""
        self.ensure_one()
        Tool = self.env["llm.tool"].sudo().with_context(active_test=False)
        prefix = (self.tool_name_prefix or "").strip()
        candidates = [f"{prefix}_{remote_name}" if prefix else remote_name]
        candidates.append(f"mcp{self.id}_{remote_name}")
        for candidate in candidates:
            candidate = candidate[:MAX_TOOL_NAME]
            if not Tool.search_count([("name", "=", candidate)]):
                return candidate
        base = candidates[-1][: MAX_TOOL_NAME - 4]
        suffix = 2
        while Tool.search_count([("name", "=", f"{base}_{suffix}")]):
            suffix += 1
        return f"{base}_{suffix}"

    def _update_tools(self, tools_data, credential=None):
        """Upsert tools by remote name.

        Shared: the server's tool set becomes exactly ``tools_data``.
        Per user: ``credential`` is linked to exactly ``tools_data``; a tool is
        deleted only when no user's grant lists it any more. The
        ``llm.tool`` record rule shows a per-user tool only to users whose own
        grant lists it.
        """
        self.ensure_one()
        Tool = self.env["llm.tool"].sudo().with_context(active_test=False)
        existing = {
            tool.mcp_remote_name or tool.name: tool
            for tool in Tool.search([("mcp_server_id", "=", self.id)])
        }
        seen = Tool.browse()

        for tool_data in tools_data:
            remote_name = tool_data.get("name")
            if not remote_name:
                continue

            input_schema = tool_data.get("inputSchema") or {}
            description = tool_data.get("description") or remote_name

            tool_values = {
                "description": description,
                "implementation": "mcp",
                "mcp_server_id": self.id,
                "mcp_remote_name": remote_name,
                "input_schema": json.dumps(input_schema),
            }

            annotations = tool_data.get("annotations") or {}
            if "title" in annotations:
                tool_values["title"] = annotations["title"]
            if "readOnlyHint" in annotations:
                tool_values["read_only_hint"] = annotations["readOnlyHint"]
            if "idempotentHint" in annotations:
                tool_values["idempotent_hint"] = annotations["idempotentHint"]
            if "destructiveHint" in annotations:
                tool_values["destructive_hint"] = annotations["destructiveHint"]
            if "openWorldHint" in annotations:
                tool_values["open_world_hint"] = annotations["openWorldHint"]

            tool = existing.get(remote_name)
            if tool:
                tool.write(tool_values)
            else:
                tool_values["name"] = self._local_tool_name(remote_name)
                tool = Tool.create(tool_values)
                existing[remote_name] = tool
            seen |= tool

        if credential:
            credential.sudo().tool_ids = [(6, 0, seen.ids)]
            self._gc_unlinked_user_tools()
        else:
            stale = Tool.browse([t.id for t in existing.values()]) - seen
            stale.unlink()
        return True

    def _gc_unlinked_user_tools(self):
        """Delete per-user tools that no remaining grant lists."""
        for server in self:
            if server.auth_scope != "per_user":
                continue
            orphans = (
                self.env["llm.tool"]
                .sudo()
                .with_context(active_test=False)
                .search(
                    [
                        ("mcp_server_id", "=", server.id),
                        ("mcp_credential_ids", "=", False),
                    ]
                )
            )
            orphans.unlink()

    def execute_tool(self, tool_name, parameters):
        """Execute a tool (by its remote name) on the MCP server"""
        self.ensure_one()

        if self.auth_scope == "per_user":
            return self._execute_tool_per_user(tool_name, parameters)

        if not self.is_connected:
            try:
                if not self.start_server():
                    raise UserError(f"Could not connect to MCP server {self.name}")
            except Exception as e:
                raise UserError(
                    f"Could not connect to MCP server {self.name}: {e!s}"
                ) from e

        if self.transport == "stdio":
            try:
                manager = self._get_manager()
                if not manager:
                    raise UserError(f"Could not connect to MCP server {self.name}")

                result = manager.call_tool(tool_name, parameters)
                if result is None:
                    raise UserError(
                        f"Failed to execute tool {tool_name} on server {self.name}"
                    )
                return result
            except Exception as e:
                error_msg = f"Error executing tool {tool_name} on MCP server: {e!s}"
                _logger.error(error_msg)
                return {"error": str(e)}
        elif self.transport == "http":
            try:
                client = self._get_http_client()
                result = client.call_tool(tool_name, parameters)
                if result is None:
                    raise UserError(
                        f"Failed to execute tool {tool_name} on server {self.name}"
                    )
                return result
            except Exception as e:
                error_text = self._mcp_mask(str(e))
                _logger.error(
                    "Error executing tool %s on MCP HTTP server: %s",
                    tool_name,
                    error_text,
                )
                return {"error": error_text}
        elif self.transport == "internal":
            return {"error": "Execution not implemented for internal transport"}

    def _execute_tool_per_user(self, tool_name, parameters):
        """tools/call as the proven initiating user, with that user's grant only."""
        self.ensure_one()
        try:
            actor = self._get_mcp_actor()
            cred = self._get_user_credential(actor)

            def allowed(credential):
                return credential.sudo().tool_ids.filtered(
                    lambda t: (t.mcp_remote_name or t.name) == tool_name
                )

            if not allowed(cred):
                self._refresh_user_tools(cred)
                cred.invalidate_recordset(["tool_ids"])
                if not allowed(cred):
                    return {
                        "error": _(
                            "The tool %(tool)s is not available to your account on "
                            'the MCP server "%(server)s".'
                        )
                        % {"tool": tool_name, "server": self.name}
                    }
            result = self._get_http_client(cred).call_tool(tool_name, parameters)
            if result is None:
                raise UserError(
                    f"Failed to execute tool {tool_name} on server {self.name}"
                )
            return result
        except Exception as e:
            error_text = self._mcp_mask(str(e))
            _logger.warning(
                "Per-user MCP call %s on server %s failed: %s",
                tool_name,
                self.id,
                error_text,
            )
            return {"error": error_text}
