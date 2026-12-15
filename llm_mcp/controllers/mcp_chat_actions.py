from odoo import _, http
from odoo.exceptions import AccessError, UserError
from odoo.http import request


class LLMMCPChatActionsController(http.Controller):
    """Authenticated browser endpoints for in-chat MCP Connect and Install confirmation cards."""

    @http.route(
        "/llm_mcp/connection_request/connect",
        type="jsonrpc",
        auth="user",
        methods=["POST"],
    )
    def connection_request_connect(self, token):
        if request.env.user.share or not request.env.user.active:
            raise AccessError(_("Only internal users can connect MCP plugins."))
        req = (
            request.env["llm.mcp.connection.request"]
            .sudo()
            .search([("token", "=", token)], limit=1)
        )
        if not req:
            raise UserError(_("Connection request not found."))
        return req.with_user(request.env.user)._start_user_connect(request.session)

    @http.route(
        "/llm_mcp/connection_request/deny",
        type="jsonrpc",
        auth="user",
        methods=["POST"],
    )
    def connection_request_deny(self, token):
        if request.env.user.share or not request.env.user.active:
            raise AccessError(_("Only internal users can decline MCP connections."))
        req = (
            request.env["llm.mcp.connection.request"]
            .sudo()
            .search([("token", "=", token)], limit=1)
        )
        if not req:
            raise UserError(_("Connection request not found."))
        if req.user_id.id != request.env.uid:
            raise AccessError(_("You can only decline your own connection request."))
        req._deny_or_cancel(outcome="denied")
        return {
            "status": req.state,
            "thread_ready": not bool(
                request.env["llm.mcp.connection.request"]._open_for_thread(
                    req.thread_id
                )
            ),
            "message": req.message_id.to_store_format() if req.message_id else None,
        }

    @http.route(
        "/llm_mcp/install_request/confirm",
        type="jsonrpc",
        auth="user",
        methods=["POST"],
    )
    def install_request_confirm(self, token):
        if request.env.user.share or not request.env.user.active:
            raise AccessError(_("Only internal users can confirm MCP installations."))
        req = (
            request.env["llm.mcp.install.request"]
            .sudo()
            .search([("token", "=", token)], limit=1)
        )
        if not req:
            raise UserError(_("Installation request not found."))
        return req.with_user(request.env.user)._confirm_install()

    @http.route(
        "/llm_mcp/install_request/deny",
        type="jsonrpc",
        auth="user",
        methods=["POST"],
    )
    def install_request_deny(self, token):
        if request.env.user.share or not request.env.user.active:
            raise AccessError(_("Only internal users can decline MCP installations."))
        req = (
            request.env["llm.mcp.install.request"]
            .sudo()
            .search([("token", "=", token)], limit=1)
        )
        if not req:
            raise UserError(_("Installation request not found."))
        if req.user_id.id != request.env.uid:
            raise AccessError(_("You can only decline your own installation request."))
        req._deny_or_cancel(outcome="denied")
        return {
            "status": req.state,
            "thread_ready": not bool(
                request.env["llm.mcp.install.request"]._open_for_thread(req.thread_id)
            ),
            "message": req.message_id.to_store_format() if req.message_id else None,
        }
