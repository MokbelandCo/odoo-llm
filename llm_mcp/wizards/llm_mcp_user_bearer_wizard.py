import hmac

from odoo import _, fields, models
from odoo.exceptions import AccessError, UserError


class LLMMCPUserBearerWizard(models.TransientModel):
    """Enter the current user's own bearer token for a per-user connection.

    ``token`` is not stored: its inverse encrypts it onto the user's
    credential when the dialog is saved, so it never lands in this table.
    """

    _name = "llm.mcp.user.bearer.wizard"
    _description = "Connect MCP Account With a Personal Bearer Token"

    server_id = fields.Many2one(
        "llm.mcp.server", required=True, readonly=True, ondelete="cascade"
    )
    token = fields.Char(
        string="Personal Token",
        compute="_compute_token",
        inverse="_inverse_token",
        help="A token issued to you by the remote system. Never paste a shared, "
        "service or administrator key here.",
    )
    credential_id = fields.Many2one("llm.mcp.user.credential", readonly=True)

    def _compute_token(self):
        self.token = False

    def _inverse_token(self):
        for wizard in self:
            token = (wizard.token or "").strip()
            if token:
                wizard.credential_id = wizard._connect(token)

    def _connect(self, token):
        self.ensure_one()
        server = self.server_id
        server.check_access_rights("read")
        server.check_access_rule("read")
        if self.env.user.share:
            raise AccessError(_("Only internal users can connect MCP accounts."))
        if server.auth_scope != "per_user" or server.auth_type != "bearer":
            raise UserError(
                _("This connection does not accept personal bearer tokens.")
            )
        shared = server.sudo().bearer_token
        if shared and hmac.compare_digest(shared.encode(), token.encode()):
            raise UserError(
                _(
                    "This is the connection's shared token, not a personal one. "
                    "Use a token issued to your own account."
                )
            )
        cred = self.env["llm.mcp.user.credential"]._store_grant(
            server.sudo(), self.env.user, "bearer", {"access_token": token}
        )
        try:
            server._refresh_user_tools(cred)
        except Exception as exc:  # noqa: BLE001 - shown on the credential
            cred.sudo().last_error = server._mcp_mask(str(exc), token)
        return cred

    def action_connect(self):
        self.ensure_one()
        cred = self.credential_id.sudo()
        if not cred:
            raise UserError(_("Enter your personal token."))
        req_token = self.env.context.get("mcp_connection_request_token")
        if req_token:
            req = (
                self.env["llm.mcp.connection.request"]
                .sudo()
                .search(
                    [("token", "=", req_token), ("user_id", "=", self.env.uid)],
                    limit=1,
                )
            )
            if req:
                req._complete_from_oauth_callback("connected")
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("MCP account connected"),
                "message": cred.last_error
                or _("%d tool(s) available to your account.") % len(cred.tool_ids),
                "type": "warning" if cred.last_error else "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }
