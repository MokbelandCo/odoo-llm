import base64
import secrets
from datetime import timedelta
from hashlib import sha256

from odoo import _, api, fields, models

from .llm_mcp_security import decrypt_secret, encrypt_secret, hash_value
from .llm_mcp_token_vault_mixin import TOKEN_VAULT_GROUP

SESSION_NONCES_KEY = "llm_mcp_oauth_nonces"
STATE_TTL = timedelta(minutes=10)
MAX_PENDING_PER_SESSION = 10


class LLMMCPOAuthState(models.Model):
    """One pending OAuth authorization code + PKCE request.

    The random ``state`` sent to the authorization server is stored only as a
    hash. The request is bound to the Odoo user that started it, to that
    user's browser session (a nonce kept in the Odoo session), to its MCP
    connection and redirect URI, and expires after ten minutes. It is
    consumed at most once, whatever the outcome.
    """

    _name = "llm.mcp.oauth.state"
    _inherit = "llm.mcp.token.vault.mixin"
    _description = "LLM MCP OAuth Authorization Request"
    _order = "id desc"

    state_hash = fields.Char(required=True, index=True, readonly=True)
    server_id = fields.Many2one(
        "llm.mcp.server", required=True, ondelete="cascade", readonly=True
    )
    user_id = fields.Many2one(
        "res.users", required=True, ondelete="cascade", readonly=True
    )
    mode = fields.Selection(
        [("shared", "Shared service identity"), ("per_user", "Per user")],
        required=True,
        readonly=True,
    )
    session_nonce_hash = fields.Char(required=True, readonly=True)
    code_verifier_enc = fields.Text(groups=TOKEN_VAULT_GROUP, readonly=True)
    redirect_uri = fields.Char(required=True, readonly=True)
    resource = fields.Char(required=True, readonly=True)
    client_id = fields.Char(readonly=True)
    token_endpoint = fields.Char(required=True, readonly=True)
    connection_request_id = fields.Many2one(
        "llm.mcp.connection.request",
        ondelete="set null",
        readonly=True,
    )
    expires_at = fields.Datetime(required=True, readonly=True)
    used_at = fields.Datetime(readonly=True)

    _sql_constraints = [
        ("state_hash_unique", "UNIQUE(state_hash)", "OAuth state must be unique."),
    ]

    @staticmethod
    def _aad(state_hash):
        return f"llm.mcp.oauth.state:{state_hash}"

    @api.model
    def _start(self, server, user, mode, session, values):
        """Create a pending request (private). Returns ``(state, code_challenge)``.

        ``session`` is the Odoo HTTP session (any mutable mapping in tests).
        """
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        nonce = secrets.token_urlsafe(32)
        state_hash = hash_value(state)
        self.sudo().create(
            {
                **values,
                "state_hash": state_hash,
                "server_id": server.id,
                "user_id": user.id,
                "mode": mode,
                "session_nonce_hash": hash_value(nonce),
                "code_verifier_enc": encrypt_secret(
                    self.env, verifier, self._aad(state_hash)
                ),
                "expires_at": fields.Datetime.now() + STATE_TTL,
            }
        )
        nonces = dict(session.get(SESSION_NONCES_KEY) or {})
        nonces[state_hash] = nonce
        session[SESSION_NONCES_KEY] = dict(
            list(nonces.items())[-MAX_PENDING_PER_SESSION:]
        )
        digest = sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        return state, challenge

    @api.model
    def _consume(self, state, session, uid):
        """Validate and burn a callback ``state`` (private).

        Returns ``(request, code_verifier, error)``. ``error`` is a message when
        the callback must be refused. The request row is marked used before any
        check, so callers must return normally (not raise) to keep that mark.
        """
        if not state:
            return self.browse(), None, _("The authorization response has no state.")
        state_hash = hash_value(state)
        nonces = dict(session.get(SESSION_NONCES_KEY) or {})
        nonce = nonces.pop(state_hash, None)
        session[SESSION_NONCES_KEY] = nonces

        self.flush_model()
        self.env.cr.execute(
            "SELECT id FROM llm_mcp_oauth_state WHERE state_hash = %s FOR UPDATE",
            [state_hash],
        )
        row = self.env.cr.fetchone()
        if not row:
            return (
                self.browse(),
                None,
                _("Unknown or expired authorization request. Start Connect again."),
            )
        auth_request = self.sudo().browse(row[0])
        if auth_request.used_at:
            return (
                auth_request,
                None,
                _("This authorization response was already used. Start Connect again."),
            )
        auth_request.used_at = fields.Datetime.now()
        if auth_request.expires_at < fields.Datetime.now():
            return (
                auth_request,
                None,
                _("The authorization request expired. Start Connect again."),
            )
        if auth_request.user_id.id != uid:
            return (
                auth_request,
                None,
                _("This authorization was started by another Odoo user."),
            )
        if not nonce or hash_value(nonce) != auth_request.session_nonce_hash:
            return (
                auth_request,
                None,
                _(
                    "This authorization was started in another browser session. "
                    "Start Connect again from this session."
                ),
            )
        verifier = decrypt_secret(
            self.env, auth_request.code_verifier_enc, self._aad(state_hash)
        )
        if not verifier:
            return auth_request, None, _("The authorization request is corrupted.")
        return auth_request, verifier, None

    @api.autovacuum
    def _gc_old_requests(self):
        limit = fields.Datetime.now() - timedelta(days=1)
        self.sudo().search([("expires_at", "<", limit)]).unlink()
