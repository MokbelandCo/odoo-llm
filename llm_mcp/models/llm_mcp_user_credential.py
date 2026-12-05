import logging
from datetime import timedelta

import psycopg2

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.modules import module as odoo_module

from .llm_mcp_http_client import (
    MCPAuthError,
    MCPHttpClient,
    MCPOAuthError,
    revoke_oauth_token,
)
from .llm_mcp_security import decrypt_secret, encrypt_secret

_logger = logging.getLogger(__name__)

TOKEN_VAULT_GROUP = "llm_mcp.group_llm_mcp_token_vault"
# Refresh slightly before expiry so a token does not lapse mid-request.
EXPIRY_SKEW = timedelta(seconds=30)
# Refresh-token errors that mean the grant is gone and the user must reconnect.
GRANT_GONE_ERRORS = {"invalid_grant", "invalid_client", "unauthorized_client"}
ISOLATED_ATTEMPTS = 3
# Longer than one token request, so a waiting worker outlasts the refresher.
ISOLATED_LOCK_TIMEOUT = 45


class LLMMCPUserCredential(models.Model):
    """One user's own grant on one per-user MCP connection.

    Tokens are encrypted (see ``llm_mcp_security``) and the ciphertext fields
    belong to a group with no members: the web client, RPC and exports never
    return them. Only private server code running with ``sudo()`` decrypts.
    """

    _name = "llm.mcp.user.credential"
    _description = "LLM MCP Per-User Credential"
    _order = "server_id, user_id"

    server_id = fields.Many2one(
        "llm.mcp.server",
        string="MCP Connection",
        required=True,
        ondelete="cascade",
        index=True,
        readonly=True,
    )
    user_id = fields.Many2one(
        "res.users",
        string="User",
        required=True,
        ondelete="cascade",
        index=True,
        readonly=True,
    )
    auth_kind = fields.Selection(
        [("oauth", "OAuth 2.1"), ("bearer", "Personal bearer token")],
        string="Credential Type",
        required=True,
        readonly=True,
    )
    state = fields.Selection(
        [
            ("connected", "Connected"),
            ("expired", "Expired - reconnect"),
            ("error", "Error - reconnect"),
        ],
        required=True,
        default="connected",
        readonly=True,
    )
    token_expiry = fields.Datetime(string="Access Token Expiry", readonly=True)
    granted_scope = fields.Char(readonly=True)
    connected_on = fields.Datetime(readonly=True)
    last_error = fields.Char(readonly=True)
    token_generation = fields.Integer(
        default=1,
        readonly=True,
        help="Increases on every connect, reconnect or disconnect. Part of the "
        "MCP session cache key, so a new grant never reuses an old session.",
    )
    access_token_enc = fields.Text(groups=TOKEN_VAULT_GROUP, copy=False, prefetch=False)
    refresh_token_enc = fields.Text(
        groups=TOKEN_VAULT_GROUP, copy=False, prefetch=False
    )
    has_refresh_token = fields.Boolean(compute="_compute_has_refresh_token")
    tool_ids = fields.Many2many(
        "llm.tool",
        "llm_mcp_credential_tool_rel",
        "credential_id",
        "tool_id",
        string="Authorized Tools",
        readonly=True,
        help="Tools the remote server listed for this user's external identity.",
    )
    tool_count = fields.Integer(compute="_compute_tool_count")

    _sql_constraints = [
        (
            "server_user_unique",
            "UNIQUE(server_id, user_id)",
            "A user has only one credential per MCP connection.",
        ),
    ]

    @api.depends("server_id", "user_id")
    def _compute_display_name(self):
        for cred in self:
            cred.display_name = f"{cred.server_id.name} / {cred.user_id.name}"

    def _compute_has_refresh_token(self):
        for cred, sudo_cred in zip(self, self.sudo()):
            cred.has_refresh_token = bool(sudo_cred.refresh_token_enc)

    @api.depends("tool_ids")
    def _compute_tool_count(self):
        for cred in self:
            cred.tool_count = len(cred.sudo().tool_ids)

    # ------------------------------------------------------------------
    # Secret storage
    # ------------------------------------------------------------------

    @staticmethod
    def _aad(server_id, user_id):
        return f"llm.mcp.user.credential:{server_id}:{user_id}"

    def _decrypt(self, field_name):
        self.ensure_one()
        cred = self.sudo()
        return decrypt_secret(
            self.env, cred[field_name], self._aad(cred.server_id.id, cred.user_id.id)
        )

    @api.model
    def _token_vals(self, server, user, payload):
        aad = self._aad(server.id, user.id)
        expiry = False
        if payload.get("expires_in"):
            expiry = fields.Datetime.now() + timedelta(
                seconds=int(payload["expires_in"])
            )
        vals = {
            "access_token_enc": encrypt_secret(
                self.env, payload.get("access_token"), aad
            ),
            "token_expiry": expiry,
        }
        if payload.get("refresh_token"):
            vals["refresh_token_enc"] = encrypt_secret(
                self.env, payload["refresh_token"], aad
            )
        if payload.get("scope"):
            vals["granted_scope"] = payload["scope"]
        return vals

    @api.model
    def _missing_scopes(self, server, granted_scope):
        """Requested scopes the authorization server did not grant.

        RFC 6749 5.1: a response without ``scope`` grants what was requested.
        """
        if not granted_scope:
            return set()
        requested = set((server.oauth_scope or "").split())
        return requested - set(granted_scope.split())

    @api.model
    def _store_grant(self, server, user, auth_kind, payload):
        """Create or replace ``user``'s grant on ``server`` (private, sudo).

        Replacing bumps ``token_generation`` and drops that user's cached MCP
        sessions only. Other users' grants are untouched.
        """
        Cred = self.sudo()
        cred = Cred.search(
            [("server_id", "=", server.id), ("user_id", "=", user.id)], limit=1
        )
        vals = self._token_vals(server, user, payload)
        if auth_kind == "oauth" and not payload.get("refresh_token"):
            vals["refresh_token_enc"] = False
        if auth_kind == "bearer":
            vals.update({"refresh_token_enc": False, "granted_scope": False})
        missing = self._missing_scopes(server, payload.get("scope"))
        vals.update(
            {
                "auth_kind": auth_kind,
                "state": "error" if missing else "connected",
                "last_error": _(
                    "The authorization server did not grant the required scope(s) %s. "
                    "Reconnect and approve them."
                )
                % ", ".join(sorted(missing))
                if missing
                else False,
                "connected_on": fields.Datetime.now(),
            }
        )
        if cred:
            vals["token_generation"] = cred.token_generation + 1
            cred.write(vals)
        else:
            vals.update({"server_id": server.id, "user_id": user.id})
            cred = Cred.create(vals)
        MCPHttpClient.discard_user(server.id, user.id)
        return cred

    @api.model
    def _record_connect_error(self, server, user, message):
        """Show a failed connect attempt without discarding a working grant."""
        Cred = self.sudo()
        cred = Cred.search(
            [("server_id", "=", server.id), ("user_id", "=", user.id)], limit=1
        )
        if cred:
            cred.last_error = message
        else:
            cred = Cred.create(
                {
                    "server_id": server.id,
                    "user_id": user.id,
                    "auth_kind": "oauth",
                    "state": "error",
                    "last_error": message,
                }
            )
        return cred

    # ------------------------------------------------------------------
    # Token use and refresh
    # ------------------------------------------------------------------

    def _reconnect_message(self):
        self.ensure_one()
        cred = self.sudo()
        reason = cred.last_error or _("The connection is no longer valid.")
        return _(
            '%(reason)s Reconnect your account to the MCP server "%(server)s" '
            "from LLM > My MCP Connections."
        ) % {"reason": reason, "server": cred.server_id.name}

    def _run_isolated(self, func):
        """Run ``func(env)`` so its writes commit on their own.

        Token refreshes rotate refresh tokens: losing the new one to a later
        rollback of the caller's transaction would disconnect the user. When
        the caller's own transaction wrote the row (it just stored the grant),
        a second connection would wait on that row forever, so ``func`` runs
        in a savepoint of the caller instead. Tests share one transaction and
        always use the savepoint.

        The separate transaction is READ COMMITTED, so a worker that waited
        on ``FOR UPDATE`` while another one committed a refresh reads the new
        token instead of failing. A serialization failure is still retried in
        a new transaction.
        """
        written_here = set(self.ids) & self._written_in_transaction(self.env.cr)
        if odoo_module.current_test or written_here:
            with self.env.cr.savepoint():
                return func(self.env)
        for attempt in range(1, ISOLATED_ATTEMPTS + 1):
            try:
                with self.env.registry.cursor() as cr:
                    cr.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                    cr.execute(f"SET LOCAL lock_timeout = '{ISOLATED_LOCK_TIMEOUT}s'")
                    return func(self.env(cr=cr))
            except psycopg2.errors.SerializationFailure:
                if attempt == ISOLATED_ATTEMPTS:
                    raise
                _logger.info(
                    "MCP credential %s changed concurrently; retrying.", self.ids
                )
            except psycopg2.errors.LockNotAvailable as exc:
                raise MCPAuthError(
                    _("Your MCP connection is busy refreshing. Try again in a moment.")
                ) from exc

    @staticmethod
    def _written_in_transaction(cr):
        """Credential ids this transaction created or wrote (not committed yet)."""
        return cr.precommit.data.setdefault("llm_mcp.written_credential_ids", set())

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        self._written_in_transaction(self.env.cr).update(records.ids)
        return records

    def write(self, vals):
        self._written_in_transaction(self.env.cr).update(self.ids)
        return super().write(vals)

    def _get_access_token(self, force_refresh=False):
        """Plain access token for this grant (private). Raises MCPAuthError."""
        self.ensure_one()
        cred = self.sudo()
        if cred.state != "connected":
            raise MCPAuthError(self._reconnect_message())
        token = self._decrypt("access_token_enc")
        if cred.auth_kind == "bearer":
            if not token:
                raise MCPAuthError(self._reconnect_message())
            return token
        fresh = (
            token
            and not force_refresh
            and (
                not cred.token_expiry
                or cred.token_expiry > fields.Datetime.now() + EXPIRY_SKEW
            )
        )
        if fresh:
            return token
        return self._refresh_access_token(cred.access_token_enc)

    def _refresh_access_token(self, seen_access_cipher):
        """Refresh this user's OAuth token under a row lock (private).

        ``SELECT ... FOR UPDATE`` serializes refreshers of the same grant
        across workers. A worker that waited sees a different access-token
        ciphertext and reuses the token the first worker obtained instead of
        spending the (possibly rotated) refresh token again. Only this row is
        locked; other users' grants refresh independently.
        """
        self.ensure_one()
        self.flush_recordset()

        def refresh(env):
            env.cr.execute(
                "SELECT access_token_enc, refresh_token_enc, state "
                "FROM llm_mcp_user_credential WHERE id = %s FOR UPDATE",
                [self.id],
            )
            row = env.cr.fetchone()
            cred = env[self._name].sudo().browse(self.id)
            if not row or row[2] != "connected":
                return None, _("Your MCP connection was removed or needs reconnecting.")
            if row[0] and row[0] != seen_access_cipher:
                return cred._decrypt("access_token_enc"), None
            refresh_token = cred._decrypt("refresh_token_enc")
            if not refresh_token:
                failure = _("Your MCP access token expired.")
                cred._set_needs_reconnect("expired", failure)
                return None, failure
            try:
                payload = cred.server_id._oauth_refresh_request(refresh_token)
            except MCPOAuthError as exc:
                if exc.error in GRANT_GONE_ERRORS or exc.status == 401:
                    failure = _(
                        "The authorization server rejected your refresh token "
                        "(expired or revoked)."
                    )
                    cred._set_needs_reconnect("expired", failure)
                    return None, failure
                return None, str(exc)
            except UserError as exc:
                return None, str(exc)
            if not payload.get("access_token"):
                return None, _("The token endpoint returned no access token.")
            cred.write(cred._token_vals(cred.server_id, cred.user_id, payload))
            return payload["access_token"], None

        token, failure = self._run_isolated(refresh)
        self.invalidate_recordset()
        if failure:
            raise MCPAuthError(
                _(
                    "%(reason)s Reconnect your account to the MCP server "
                    '"%(server)s" from LLM > My MCP Connections.'
                )
                % {"reason": failure, "server": self.sudo().server_id.name}
            )
        return token

    def _set_needs_reconnect(self, state, message, clear_tokens=True):
        vals = {"state": state, "last_error": message}
        if clear_tokens:
            vals.update(
                {
                    "access_token_enc": False,
                    "refresh_token_enc": False,
                    "token_expiry": False,
                }
            )
        self.sudo().write(vals)
        for cred in self.sudo():
            MCPHttpClient.discard_user(cred.server_id.id, cred.user_id.id)

    def _mark_rejected(self, state, message, clear_tokens=False):
        """Persist a 401/403 outcome even if the caller's transaction rolls back."""
        self.ensure_one()
        self.flush_recordset()
        self._run_isolated(
            lambda env: (
                env[self._name]
                .browse(self.id)
                ._set_needs_reconnect(state, message, clear_tokens=clear_tokens)
            )
        )
        self.invalidate_recordset()

    # ------------------------------------------------------------------
    # Disconnect / revoke
    # ------------------------------------------------------------------

    def _revoke(self):
        """Revoke and delete grants (private). Other users stay connected."""
        servers = self.env["llm.mcp.server"]
        for cred in self.sudo():
            server = cred.server_id
            servers |= server
            if cred.auth_kind == "oauth":
                endpoint = server.sudo().oauth_revocation_endpoint
                client_id = server.sudo().oauth_client_id
                client_secret = server.sudo().oauth_client_secret
                for field_name, hint in (
                    ("refresh_token_enc", "refresh_token"),
                    ("access_token_enc", "access_token"),
                ):
                    revoke_oauth_token(
                        endpoint,
                        cred._decrypt(field_name),
                        hint,
                        client_id=client_id,
                        client_secret=client_secret,
                    )
            MCPHttpClient.discard_user(server.id, cred.user_id.id)
        self.sudo().unlink()
        for server in servers:
            server._gc_unlinked_user_tools()
        return True

    def action_disconnect(self):
        """Disconnect: the owner, or an administrator revoking one user's grant."""
        is_admin = self.env.user._is_system()
        for cred in self:
            if cred.user_id != self.env.user and not is_admin:
                raise AccessError(_("You can only disconnect your own MCP account."))
        count = len(self)
        self._revoke()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("MCP account disconnected"),
                "message": _("%d MCP connection(s) revoked.") % count,
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    def unlink(self):
        for cred in self.sudo():
            MCPHttpClient.discard_user(cred.server_id.id, cred.user_id.id)
        return super().unlink()
