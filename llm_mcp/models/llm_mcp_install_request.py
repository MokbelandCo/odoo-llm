import json
import logging
import secrets
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

_logger = logging.getLogger(__name__)

INSTALL_REQUEST_TTL = timedelta(minutes=10)
OPEN_INSTALL_STATES = ("pending",)
STATUS_MCP_INSTALL_PENDING = "mcp_install_pending"
BUS_INSTALL_RESOLVED = "llm_mcp/install_resolved"


class LLMMCPInstallRequest(models.Model):
    """Pending user confirmation for AI-proposed MCP client plugin installation (mh-1765).

    No ``llm.mcp.server`` record is persisted and no outbound network call is
    made until the authorized user explicitly clicks Confirm in chat.
    """

    _name = "llm.mcp.install.request"
    _description = "LLM MCP Plugin Install Confirmation Request"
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
    tool_call_id = fields.Char(readonly=True, index=True)
    tool_name = fields.Char(readonly=True)
    spec_json = fields.Text(required=True, readonly=True)
    server_name = fields.Char(required=True, readonly=True)
    server_url = fields.Char(required=True, readonly=True)
    transport = fields.Char(required=True, readonly=True)
    auth_scope = fields.Char(required=True, readonly=True)
    auth_type = fields.Char(required=True, readonly=True)
    scope_label = fields.Char(required=True, readonly=True)
    requested_permissions = fields.Char(readonly=True)
    test_connection = fields.Boolean(default=False, readonly=True)
    discover_tools = fields.Boolean(default=False, readonly=True)
    state = fields.Selection(
        [
            ("pending", "Pending User Confirmation"),
            ("confirmed", "Installed"),
            ("denied", "Declined by User"),
            ("cancelled", "Cancelled"),
            ("expired", "Expired"),
            ("failed", "Failed"),
        ],
        default="pending",
        required=True,
        index=True,
        readonly=True,
    )
    created_server_id = fields.Many2one(
        "llm.mcp.server",
        string="Created MCP Client",
        ondelete="set null",
        readonly=True,
    )
    expires_at = fields.Datetime(required=True, readonly=True)
    resolved_at = fields.Datetime(readonly=True)
    error_message = fields.Char(readonly=True)

    _token_unique = models.Constraint(
        'UNIQUE(token)',
        'Install request token must be unique.',
    )

    def _to_event_payload(self):
        self.ensure_one()
        req = self.sudo()
        return {
            "token": req.token,
            "thread_id": req.thread_id.id,
            "server_name": req.server_name,
            "server_url": req.server_url,
            "transport": req.transport,
            "auth_scope": req.auth_scope,
            "auth_type": req.auth_type,
            "scope_label": req.scope_label,
            "requested_permissions": req.requested_permissions or "",
            "state": req.state,
            "created_server_id": req.created_server_id.id or None,
            "expires_at": fields.Datetime.to_string(req.expires_at)
            if req.expires_at
            else None,
            "error_message": req.error_message or "",
        }

    def _lock_for_update(self):
        self.ensure_one()
        self.flush_model()
        self.env.cr.execute(
            "SELECT id FROM llm_mcp_install_request WHERE id = %s FOR UPDATE",
            [self.id],
        )
        self.invalidate_recordset()

    @api.model
    def _propose_install(self, thread, user, spec, tool_call=None):
        """Validate ``spec`` without side effects and create a pending confirmation card."""
        if not user or not user.active or user.share:
            raise AccessError(
                _("Only active internal users can install MCP plugins.")
            )
        # Validate spec BEFORE creating any confirmation request (zero network side effects).
        normalized = self.env["llm.mcp.server"]._validate_and_normalize_client_spec(
            spec,
            allow_stdio=False,
            actor_user=user,
            resolve_dns=True,
        )

        call_id = tool_call.get("id") if isinstance(tool_call, dict) else None
        if call_id:
            existing = self.sudo().search(
                [("thread_id", "=", thread.id), ("tool_call_id", "=", call_id)],
                limit=1,
            )
            if existing and existing.message_id:
                return (
                    existing,
                    existing.message_id,
                    {
                        "type": "mcp_install_confirmation_required",
                        "request": existing._to_event_payload(),
                    },
                )

        scope_label = (
            _("Tenant-wide (shared)")
            if normalized["auth_scope"] == "shared"
            else _("User-scoped (per-user)")
        )
        perms = normalized.get("oauth_scope") or (
            _("No external credentials") if normalized["auth_type"] == "none" else normalized["auth_type"]
        )
        tool_name = (
            (tool_call.get("function") or {}).get("name")
            if isinstance(tool_call, dict)
            else "install_mcp_plugin"
        )
        req = self.sudo().create(
            {
                "token": secrets.token_urlsafe(24),
                "thread_id": thread.id,
                "user_id": user.id,
                "tool_call_id": call_id or f"mcp_inst_{secrets.token_hex(8)}",
                "tool_name": tool_name,
                "spec_json": json.dumps(normalized),
                "server_name": normalized["name"],
                "server_url": normalized["url"],
                "transport": normalized["transport"],
                "auth_scope": normalized["auth_scope"],
                "auth_type": normalized["auth_type"],
                "scope_label": scope_label,
                "requested_permissions": perms,
                "test_connection": bool(spec.get("test_connection")),
                "discover_tools": bool(spec.get("discover_tools")),
                "state": "pending",
                "expires_at": fields.Datetime.now() + INSTALL_REQUEST_TTL,
            }
        )
        payload = req._to_event_payload()
        message = thread.message_post(
            body=_("Confirmation required to install MCP plugin '%s'.")
            % normalized["name"],
            body_json={
                "type": "tool_execution",
                "tool_call_id": req.tool_call_id,
                "tool_call": tool_call or {},
                "status": STATUS_MCP_INSTALL_PENDING,
                "tool_name": tool_name,
                "arguments": {
                    "name": normalized["name"],
                    "url": normalized["url"],
                    "transport": normalized["transport"],
                    "auth_scope": normalized["auth_scope"],
                    "auth_type": normalized["auth_type"],
                },
                "mcp_install_request": payload,
            },
            llm_role="tool",
            author_id=False,
        )
        req.write({"message_id": message.id})
        event = {"type": "mcp_install_confirmation_required", "request": payload}
        return req, message, event

    def _confirm_install(self):
        """Persist the MCP client through the shared backend service on explicit user confirmation."""
        self.ensure_one()
        if self.env.user.share or not self.env.user.active:
            raise AccessError(_("Only active internal users can confirm MCP installation."))
        req = self.sudo()
        req._lock_for_update()
        if req.user_id.id != self.env.uid:
            raise AccessError(
                _("You can only confirm your own MCP installation request.")
            )
        if req.state != "pending":
            return {
                "status": "duplicate" if req.state == "confirmed" else req.state,
                "message": req.message_id.to_store_format() if req.message_id else None,
                "thread_ready": not bool(self._open_for_thread(req.thread_id)),
            }
        if req.expires_at < fields.Datetime.now():
            req._deny_or_cancel(outcome="expired")
            return {
                "status": "expired",
                "message": req.message_id.to_store_format() if req.message_id else None,
                "thread_ready": not bool(self._open_for_thread(req.thread_id)),
            }

        spec = json.loads(req.spec_json or "{}")
        try:
            with self.env.cr.savepoint():
                result = self.env["llm.mcp.server"]._create_mcp_client_service(
                    spec,
                    actor_user=self.env.user,
                    allow_stdio=False,
                    test_connection=req.test_connection,
                    discover_tools=req.discover_tools,
                )
        except (AccessError, UserError, ValidationError) as exc:
            err = str(exc.args[0] if exc.args else exc)
            req.write(
                {
                    "state": "failed",
                    "resolved_at": fields.Datetime.now(),
                    "error_message": err,
                }
            )
            req._update_tool_message(status="error", error=err)
            req._notify_bus()
            return {
                "status": "failed",
                "error": err,
                "message": req.message_id.to_store_format() if req.message_id else None,
                "thread_ready": not bool(self._open_for_thread(req.thread_id)),
            }

        server_id = result["client_id"]
        req.write(
            {
                "state": "confirmed",
                "created_server_id": server_id,
                "resolved_at": fields.Datetime.now(),
                "error_message": False,
            }
        )
        req._update_tool_message(status="completed", result=result)
        req._notify_bus()
        return {
            "status": "confirmed",
            "result": result,
            "message": req.message_id.to_store_format() if req.message_id else None,
            "thread_ready": not bool(self._open_for_thread(req.thread_id)),
        }

    def _deny_or_cancel(self, outcome="denied", reason=None):
        now = fields.Datetime.now()
        updated_messages = self.env["mail.message"]
        for rec in self.sudo():
            rec._lock_for_update()
            if rec.state not in OPEN_INSTALL_STATES:
                continue
            default_reasons = {
                "denied": _("The user declined installing MCP plugin '%s'.")
                % rec.server_name,
                "cancelled": _("Installation request for MCP plugin '%s' was cancelled.")
                % rec.server_name,
                "expired": _("Installation request for MCP plugin '%s' expired.")
                % rec.server_name,
            }
            msg = reason or default_reasons.get(outcome, _("Installation cancelled."))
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
                ("state", "in", list(OPEN_INSTALL_STATES)),
            ]
        )

    @api.model
    def _expire_overdue(self, thread=None):
        domain = [
            ("state", "in", list(OPEN_INSTALL_STATES)),
            ("expires_at", "<", fields.Datetime.now()),
        ]
        if thread:
            domain.append(("thread_id", "=", thread.id))
        overdue = self.sudo().search(domain)
        if not overdue:
            return self.env["mail.message"]
        return overdue._deny_or_cancel(outcome="expired")

    def _update_tool_message(self, status, result=None, error=None):
        self.ensure_one()
        if not self.message_id:
            return self.env["mail.message"]
        data = dict(self.message_id.body_json or {})
        data["status"] = status
        data["mcp_install_request"] = self._to_event_payload()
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
            self.env["bus.bus"]._sendone(partner, BUS_INSTALL_RESOLVED, payload)
        except Exception:  # noqa: BLE001
            _logger.debug("Could not send bus notification for MCP install request %s", self.id)
