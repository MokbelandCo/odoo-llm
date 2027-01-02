import json
import logging
import secrets
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.llm_tool.tool_result import ToolResultError, tool_error_text

from .llm_mcp_security import ACTOR_CONTEXT_KEY, sign_actor

_logger = logging.getLogger(__name__)

CONNECTION_REQUEST_TTL = timedelta(minutes=10)
OPEN_CONNECTION_STATES = ("pending", "authorizing")
STATUS_MCP_AUTH_PENDING = "mcp_auth_pending"
BUS_CONNECTION_RESOLVED = "llm_mcp/connection_resolved"


class LLMMCPConnectionRequest(models.Model):
    """Single shared backend coordinator for in-chat per-user MCP OAuth handoff.

    Invoked identically by:
    1. Harness interception when the model calls an eligible per-user MCP tool
       for a user without a valid OAuth credential (``source='intercept'``).
    2. Model-callable ``request_mcp_connection(client_id)`` when a disconnected
       plugin's tools are not yet advertised (``source='tool_request'``).
    3. Newly installed per-user OAuth plugins (``source='install'``).

    Guarantees:
    * Only a real user click launches the existing per-user OAuth flow.
    * The model never sees credentials, tokens, PKCE verifiers, or state secrets.
    * Suspended tool calls resume **exactly once** after verified OAuth callback
      and full re-authorization (effective tool set + ACL + per-user grant).
    * Denial, cancel, expiry, stale chat, and duplicate callbacks never execute
      the protected tool and never loop/re-prompt.
    """

    _name = "llm.mcp.connection.request"
    _description = "LLM MCP In-Chat Connection Request"
    _order = "id desc"

    token = fields.Char(required=True, index=True, readonly=True)
    thread_id = fields.Many2one(
        "llm.thread",
        string="Chat Thread",
        required=True,
        ondelete="cascade",
        index=True,
        readonly=True,
    )
    server_id = fields.Many2one(
        "llm.mcp.server",
        string="MCP Client",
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
    message_id = fields.Many2one(
        "mail.message",
        string="Tool Message",
        ondelete="set null",
        readonly=True,
    )
    source = fields.Selection(
        [
            ("intercept", "Tool Interception"),
            ("tool_request", "Connection Request Tool"),
            ("install", "Plugin Installation"),
        ],
        required=True,
        readonly=True,
    )
    state = fields.Selection(
        [
            ("pending", "Pending User Action"),
            ("authorizing", "Authorizing"),
            ("resumed", "Connected & Resumed"),
            ("denied", "Denied by User"),
            ("cancelled", "Cancelled"),
            ("expired", "Expired"),
            ("failed", "Failed"),
        ],
        default="pending",
        required=True,
        index=True,
        readonly=True,
    )
    tool_call_id = fields.Char(readonly=True, index=True)
    tool_id = fields.Many2one(
        "llm.tool",
        string="Suspended Tool",
        ondelete="set null",
        readonly=True,
    )
    tool_name = fields.Char(readonly=True)
    tool_arguments_json = fields.Text(readonly=True)
    expires_at = fields.Datetime(required=True, readonly=True)
    resolved_at = fields.Datetime(readonly=True)
    error_message = fields.Char(readonly=True)

    _sql_constraints = [
        ("token_unique", "UNIQUE(token)", "Connection request token must be unique."),
    ]

    # ------------------------------------------------------------------
    # Payload helpers (never include secrets/tokens)
    # ------------------------------------------------------------------

    def _to_event_payload(self):
        self.ensure_one()
        req = self.sudo()
        server = req.server_id
        return {
            "token": req.token,
            "thread_id": req.thread_id.id,
            "client_id": server.id,
            "client_name": server.name,
            "client_description": (server.plugin_description or "")[:300],
            "auth_type": server.auth_type,
            "source": req.source,
            "state": req.state,
            "tool_name": req.tool_name or "",
            "expires_at": fields.Datetime.to_string(req.expires_at)
            if req.expires_at
            else None,
            "error_message": req.error_message or "",
        }

    # ------------------------------------------------------------------
    # Coordinator entry point (shared by all 3 paths)
    # ------------------------------------------------------------------

    @api.model
    def _has_recent_denial(self, thread, server, user):
        """Return True if ``user`` already declined connecting ``server`` since the latest user message."""
        last_user_msg = self.env["mail.message"].sudo().search(
            [
                ("model", "=", "llm.thread"),
                ("res_id", "=", thread.id),
                ("llm_role", "=", "user"),
            ],
            order="id desc",
            limit=1,
        )
        domain = [
            ("thread_id", "=", thread.id),
            ("server_id", "=", server.id),
            ("user_id", "=", user.id),
            ("state", "=", "denied"),
        ]
        if last_user_msg:
            domain.append(("create_date", ">=", last_user_msg.create_date))
        return bool(self.sudo().search_count(domain, limit=1))

    @api.model
    def _request_connection(
        self,
        thread,
        server,
        user,
        source,
        tool_call=None,
        tool=None,
        arguments=None,
    ):
        """Create (or reuse) a pending in-chat connection request and tool message.

        Returns ``(request_record, tool_message, stream_event)``.
        Raises ``AccessError`` or ``UserError`` when the caller/server is not
        eligible or when the user already declined this plugin in the current turn.
        """
        if not user or not user.active or user.share:
            raise AccessError(
                _("Only active internal users can connect per-user MCP plugins.")
            )
        server_sudo = server.sudo()
        if not server_sudo or not server_sudo.exists() or not server_sudo.is_active:
            raise UserError(_("The requested MCP plugin is not active."))
        if not server_sudo._mcp_is_user_eligible(user):
            raise AccessError(
                _("You are not eligible to access the MCP plugin '%s'.")
                % server_sudo.name
            )
        if server_sudo.auth_scope != "per_user":
            raise UserError(
                _("The MCP plugin '%s' does not use per-user authentication.")
                % server_sudo.name
            )
        if getattr(server_sudo, "mh_managed", False):
            raise UserError(
                _(
                    "The MCP plugin '%s' is system-managed and provisioned automatically; "
                    "manual OAuth connection is disabled."
                )
                % server_sudo.name
            )
        if self._has_recent_denial(thread, server_sudo, user):
            raise UserError(
                _(
                    "You already declined connecting '%s' in this turn. "
                    "Ask again explicitly if you want to connect later."
                )
                % server_sudo.name
            )

        call_id = tool_call.get("id") if isinstance(tool_call, dict) else None
        if call_id:
            existing = self.sudo().search(
                [
                    ("thread_id", "=", thread.id),
                    ("tool_call_id", "=", call_id),
                ],
                limit=1,
            )
            if existing and existing.message_id:
                return (
                    existing,
                    existing.message_id,
                    {
                        "type": "mcp_connection_required",
                        "request": existing._to_event_payload(),
                    },
                )

        tool_name = (
            tool.name
            if tool
            else (
                (tool_call.get("function") or {}).get("name")
                if isinstance(tool_call, dict)
                else "request_mcp_connection"
            )
        )
        req = self.sudo().create(
            {
                "token": secrets.token_urlsafe(24),
                "thread_id": thread.id,
                "server_id": server_sudo.id,
                "user_id": user.id,
                "source": source,
                "state": "pending",
                "tool_call_id": call_id or f"mcp_conn_{secrets.token_hex(8)}",
                "tool_id": tool.id if tool else False,
                "tool_name": tool_name,
                "tool_arguments_json": json.dumps(arguments or {}),
                "expires_at": fields.Datetime.now() + CONNECTION_REQUEST_TTL,
            }
        )
        payload = req._to_event_payload()
        message = thread.message_post(
            body=_("Connection required for MCP plugin '%s'.") % server_sudo.name,
            body_json={
                "type": "tool_execution",
                "tool_call_id": req.tool_call_id,
                "tool_call": tool_call or {},
                "status": STATUS_MCP_AUTH_PENDING,
                "tool_name": tool_name,
                "arguments": arguments or {},
                "mcp_connection_request": payload,
            },
            llm_role="tool",
            author_id=False,
        )
        req.write({"message_id": message.id})
        event = {"type": "mcp_connection_required", "request": payload}
        return req, message, event

    # ------------------------------------------------------------------
    # User-initiated Connect (browser click only)
    # ------------------------------------------------------------------

    def _lock_for_update(self):
        self.ensure_one()
        self.flush_model()
        self.env.cr.execute(
            "SELECT id FROM llm_mcp_connection_request WHERE id = %s FOR UPDATE",
            [self.id],
        )
        self.invalidate_recordset()

    def _start_user_connect(self, session):
        """Launch the existing per-user OAuth / bearer flow on explicit user click."""
        self.ensure_one()
        if self.env.user.share or not self.env.user.active:
            raise AccessError(_("Only active internal users can connect MCP plugins."))
        req = self.sudo()
        req._lock_for_update()
        if req.user_id.id != self.env.uid:
            raise AccessError(
                _("You can only connect your own MCP connection request.")
            )
        if req.state != "pending":
            raise UserError(
                _("This connection request is no longer pending (state: %s).")
                % req.state
            )
        if req.expires_at < fields.Datetime.now():
            req._deny_or_cancel(
                outcome="expired",
                reason=_("This connection request expired before you connected."),
            )
            raise UserError(_("This connection request has expired."))

        server = req.server_id
        if not server.is_active or not server._mcp_is_user_eligible(self.env.user):
            req._deny_or_cancel(
                outcome="failed",
                reason=_("This MCP plugin is no longer active or eligible."),
            )
            raise UserError(_("This MCP plugin is no longer available."))

        if server.auth_type == "bearer":
            req.write({"state": "authorizing"})
            req._sync_message_payload()
            return {
                "status": "bearer_wizard",
                "action": {
                    "type": "ir.actions.act_window",
                    "name": _("Personal Bearer Token"),
                    "res_model": "llm.mcp.user.bearer.wizard",
                    "view_mode": "form",
                    "target": "new",
                    "context": {
                        "default_server_id": server.id,
                        "mcp_connection_request_token": req.token,
                    },
                },
            }

        action = server.with_user(self.env.user)._start_oauth_authorization(
            "per_user",
            session,
            user=self.env.user,
            connection_request=req,
        )
        req.write({"state": "authorizing"})
        req._sync_message_payload()
        return {"status": "redirect", "url": action["url"]}

    # ------------------------------------------------------------------
    # Completion after verified OAuth callback (exactly-once resume)
    # ------------------------------------------------------------------

    def _complete_from_oauth_callback(self, status, message=""):
        """Resume or fail the suspended request after verified OAuth callback.

        Runs under ``FOR UPDATE`` so duplicate callbacks are safe no-ops and
        the suspended tool call executes at most once.
        """
        self.ensure_one()
        req = self.sudo()
        req._lock_for_update()
        if req.state not in OPEN_CONNECTION_STATES:
            return {"status": "duplicate", "state": req.state}

        if req.expires_at < fields.Datetime.now():
            req._deny_or_cancel(
                outcome="expired",
                reason=_("The connection request expired before authorization completed."),
            )
            return {"status": "expired", "state": "expired"}

        server = req.server_id
        user = req.user_id

        if status != "connected":
            err = server._mcp_mask(
                message or _("MCP authorization was not completed.")
            )
            req._deny_or_cancel(outcome="failed", reason=err)
            return {"status": "failed", "state": "failed"}

        if not user.active or user.share or not server.is_active or not server._mcp_is_user_eligible(user):
            req._deny_or_cancel(
                outcome="failed",
                reason=_("User or MCP plugin is no longer eligible after authentication."),
            )
            return {"status": "failed", "state": "failed"}

        cred = (
            self.env["llm.mcp.user.credential"]
            .sudo()
            .search([("server_id", "=", server.id), ("user_id", "=", user.id)], limit=1)
        )
        if not cred or cred.state != "connected":
            req._deny_or_cancel(
                outcome="failed",
                reason=_("No active per-user MCP credential was stored."),
            )
            return {"status": "failed", "state": "failed"}

        tool_status = "completed"
        tool_result = None
        tool_error = None

        if req.source == "intercept" and req.tool_id:
            # Re-verify ALL permissions & effective tool set before executing.
            # OAuth success alone never grants tool permissions.
            thread_as_user = req.thread_id.with_user(user)
            tool_as_user = req.tool_id.with_user(user)
            authorized = False
            try:
                tool_as_user.check_access_rights("read")
                tool_as_user.check_access_rule("read")
                effective = thread_as_user._get_effective_tools()
                authorized = bool(
                    req.tool_id.active
                    and req.tool_id in effective
                    and req.tool_id in cred.tool_ids
                )
            except AccessError:
                authorized = False

            if not authorized:
                tool_status = "error"
                tool_error = _(
                    "Connected to '%(server)s', but you are not authorized to execute "
                    "tool '%(tool)s' in this conversation."
                ) % {"server": server.name, "tool": req.tool_name}
            else:
                try:
                    args = json.loads(req.tool_arguments_json or "{}")
                except ValueError:
                    args = {}
                try:
                    actor_ctx = {ACTOR_CONTEXT_KEY: sign_actor(self.env, user.id)}
                    tool_result = tool_as_user.with_context(**actor_ctx).execute(args)
                except Exception as exc:  # noqa: BLE001
                    tool_status = "error"
                    tool_error = server._mcp_mask(tool_error_text(exc))
                    if (
                        isinstance(exc, ToolResultError)
                        and not req.tool_id.read_only_hint
                    ):
                        tool_error = f"{tool_error} {req.tool_id._unknown_outcome_text()}"
        else:
            tool_names = sorted(cred.tool_ids.filtered("active").mapped("name"))
            tool_result = {
                "status": "connected",
                "client_id": server.id,
                "name": server.name,
                "tool_count": len(tool_names),
                "tools": tool_names[:50],
            }

        req.write(
            {
                "state": "resumed",
                "resolved_at": fields.Datetime.now(),
                "error_message": tool_error or False,
            }
        )
        req._update_tool_message(
            status=tool_status,
            result=tool_result,
            error=tool_error,
        )
        req._notify_bus()
        return {"status": "resumed", "state": "resumed"}

    # ------------------------------------------------------------------
    # Deny / Cancel / Expire
    # ------------------------------------------------------------------

    def _deny_or_cancel(self, outcome="denied", reason=None):
        """Transition open request(s) to denied/cancelled/expired/failed without executing the tool."""
        now = fields.Datetime.now()
        updated_messages = self.env["mail.message"]
        for rec in self.sudo():
            rec._lock_for_update()
            if rec.state not in OPEN_CONNECTION_STATES:
                continue
            default_reasons = {
                "denied": _(
                    "The user declined to connect MCP plugin '%s'. "
                    "Do not re-prompt unless the user explicitly asks."
                )
                % rec.server_id.name,
                "cancelled": _(
                    "Connection request for MCP plugin '%s' was cancelled."
                )
                % rec.server_id.name,
                "expired": _(
                    "Connection request for MCP plugin '%s' expired."
                )
                % rec.server_id.name,
                "failed": _(
                    "Connection request for MCP plugin '%s' failed."
                )
                % rec.server_id.name,
            }
            msg = reason or default_reasons.get(outcome, _("Connection not completed."))
            rec.write(
                {
                    "state": outcome,
                    "resolved_at": now,
                    "error_message": msg,
                }
            )
            updated_messages |= rec._update_tool_message(status="error", error=msg)
            rec._notify_bus()
        return updated_messages

    @api.model
    def _open_for_thread(self, thread):
        return self.sudo().search(
            [
                ("thread_id", "=", thread.id),
                ("state", "in", list(OPEN_CONNECTION_STATES)),
            ]
        )

    @api.model
    def _expire_overdue(self, thread=None):
        domain = [
            ("state", "in", list(OPEN_CONNECTION_STATES)),
            ("expires_at", "<", fields.Datetime.now()),
        ]
        if thread:
            domain.append(("thread_id", "=", thread.id))
        overdue = self.sudo().search(domain)
        if not overdue:
            return self.env["mail.message"]
        return overdue._deny_or_cancel(outcome="expired")

    def _sync_message_payload(self):
        self.ensure_one()
        if not self.message_id:
            return self.env["mail.message"]
        data = dict(self.message_id.body_json or {})
        data["mcp_connection_request"] = self._to_event_payload()
        self.message_id.sudo().write({"body_json": data})
        return self.message_id

    def _update_tool_message(self, status, result=None, error=None):
        self.ensure_one()
        if not self.message_id:
            return self.env["mail.message"]
        data = dict(self.message_id.body_json or {})
        data["status"] = status
        data["mcp_connection_request"] = self._to_event_payload()
        if result is not None:
            data["result"] = result
            data.pop("error", None)
        if error is not None:
            data["error"] = error
        self.message_id.sudo().write({"body_json": data})
        return self.message_id

    def _notify_bus(self):
        self.ensure_one()
        partner = self.user_id.partner_id
        if not partner:
            return
        payload = {
            "thread_id": self.thread_id.id,
            "token": self.token,
            "state": self.state,
            "thread_ready": not bool(self._open_for_thread(self.thread_id)),
            "message": self.message_id.to_store_format() if self.message_id else None,
        }
        try:
            self.env["bus.bus"]._sendone(partner, BUS_CONNECTION_RESOLVED, payload)
        except Exception:  # noqa: BLE001 - best-effort UI notification
            _logger.debug("Could not send bus notification for MCP connection request %s", self.id)
