import json
import logging

from odoo import _, api, models, tools as odoo_tools
from odoo.exceptions import AccessError, UserError, ValidationError

_logger = logging.getLogger(__name__)

MCP_PLUGINS_START = "[mcp_plugins]"
MCP_PLUGINS_END = "[/mcp_plugins]"
MAX_MCP_PLUGINS_IN_PROMPT = 20
MAX_PLUGIN_DESC_CHARS = 250
MAX_PLUGIN_INSTR_CHARS = 800
MAX_TOTAL_PLUGINS_PROMPT_CHARS = 6000


class LLMThread(models.Model):
    _inherit = "llm.thread"

    # ------------------------------------------------------------------
    # Plugin instructions injection (mh-1764)
    # ------------------------------------------------------------------

    def _mcp_plugin_instructions_block(self):
        """Build a bounded, user-scoped system block listing all active eligible MCP plugins.

        Includes plugins that are not yet connected or whose tools are not yet
        loaded, with accurate connection state and zero secrets. Returns empty
        string for portal/public/ineligible users or when no plugins are eligible.
        """
        self.ensure_one()
        audience_user = self._get_tool_audience_user()
        if not audience_user or not audience_user.active or audience_user.share:
            return ""
        servers = self.env["llm.mcp.server"]._mcp_eligible_plugins_for_user(audience_user)
        if not servers:
            return ""

        lines = [
            MCP_PLUGINS_START,
            "Available MCP plugins for this user (do not ask for credentials; "
            "call advertised MCP tools directly, or use request_mcp_connection(client_id) "
            "for disconnected plugins whose tools are not yet loaded, or "
            "refresh_mcp_tools(client_id) to refresh one plugin's tool catalog):",
        ]
        total_len = sum(len(line) + 1 for line in lines) + len(MCP_PLUGINS_END) + 2

        for server in servers[:MAX_MCP_PLUGINS_IN_PROMPT]:
            info = server._mcp_user_plugin_status(audience_user)
            prefix_part = (
                f", prefix='{info['tool_name_prefix']}'"
                if info["tool_name_prefix"]
                else ""
            )
            entry_lines = [
                f"- Plugin #{info['client_id']} '{info['name']}' "
                f"(state={info['connection_state']}, loaded_tools={info['loaded_tool_count']}{prefix_part})"
            ]
            desc = (info["description"] or "").strip()
            if desc:
                if len(desc) > MAX_PLUGIN_DESC_CHARS:
                    desc = desc[: MAX_PLUGIN_DESC_CHARS - 1] + "…"
                entry_lines.append(f"  Description: {desc}")
            instr = (info["llm_instructions"] or "").strip()
            if instr:
                if len(instr) > MAX_PLUGIN_INSTR_CHARS:
                    instr = instr[: MAX_PLUGIN_INSTR_CHARS - 1] + "…"
                entry_lines.append(f"  Instructions: {instr}")
            chunk = "\n".join(entry_lines)
            if total_len + len(chunk) + 1 > MAX_TOTAL_PLUGINS_PROMPT_CHARS:
                lines.append("- ...(additional MCP plugins truncated for context budget)")
                break
            lines.append(chunk)
            total_len += len(chunk) + 1

        lines.append(MCP_PLUGINS_END)
        return "\n".join(lines)

    def get_prepend_messages(self):
        prepend = list(super().get_prepend_messages() or [])
        block = self._mcp_plugin_instructions_block()
        if not block:
            return prepend
        # Idempotent: avoid duplicating the block if already present.
        for msg in prepend:
            content = msg.get("content")
            if isinstance(content, str) and MCP_PLUGINS_START in content:
                return prepend
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and MCP_PLUGINS_START in (part.get("text") or ""):
                        return prepend
        prepend.append({"role": "system", "content": block})
        return prepend

    # ------------------------------------------------------------------
    # Harness interception & pending request lifecycle (mh-1764, mh-1765)
    # ------------------------------------------------------------------

    def _mcp_parse_tool_call(self, tool_call):
        if not isinstance(tool_call, dict):
            return None, {}
        func = tool_call.get("function") or {}
        name = func.get("name")
        raw_args = func.get("arguments") or "{}"
        if isinstance(raw_args, dict):
            args = raw_args
        else:
            try:
                args = json.loads(raw_args) if raw_args else {}
            except ValueError:
                args = {}
        return name, args if isinstance(args, dict) else {}

    def _mcp_post_tool_error(self, tool_call, error_text):
        msg = self.env["mail.message"].create_tool_error_message(
            tool_call if isinstance(tool_call, dict) else {},
            error_text,
            thread_model=self,
        )
        yield {"type": "message_create", "message": msg.to_store_format()}
        return msg

    def _mcp_post_tool_completed(self, tool_call, tool_name, arguments, result):
        msg = self.message_post(
            body=_("Tool '%s' completed.") % tool_name,
            body_json={
                "type": "tool_execution",
                "tool_call_id": tool_call.get("id") if isinstance(tool_call, dict) else "",
                "tool_call": tool_call if isinstance(tool_call, dict) else {},
                "status": "completed",
                "tool_name": tool_name,
                "arguments": arguments,
                "result": result,
            },
            llm_role="tool",
            author_id=False,
        )
        yield {"type": "message_create", "message": msg.to_store_format()}
        return msg

    def _execute_tool_call(self, tool_call, assistant_message):
        name, arguments = self._mcp_parse_tool_call(tool_call)
        if not name:
            return (yield from super()._execute_tool_call(tool_call, assistant_message))

        # 1. Model-callable request_mcp_connection(client_id) -> shared coordinator
        if name == "request_mcp_connection":
            return (yield from self._mcp_handle_request_connection_tool(tool_call, arguments))

        # 2. Model-callable install_mcp_plugin(...) -> explicit confirmation card
        if name in ("install_mcp_plugin", "create_mcp_client"):
            return (yield from self._mcp_handle_install_plugin_tool(tool_call, arguments))

        # 3. Primary path: intercept direct call to a per-user MCP tool when OAuth is missing/expired
        tool = (
            self.env["llm.tool"]
            .sudo()
            .with_context(active_test=False)
            .search([("name", "=", name), ("implementation", "=", "mcp")], limit=1)
        )
        if (
            tool
            and tool.mcp_server_id
            and tool.mcp_server_id.auth_scope == "per_user"
            and not getattr(tool.mcp_server_id, "mh_managed", False)
        ):
            server = tool.mcp_server_id.sudo()
            audience_user = self._get_tool_audience_user()
            if audience_user.share or not audience_user.active:
                return (
                    yield from self._mcp_post_tool_error(
                        tool_call,
                        _("MCP tools are only available to active internal users."),
                    )
                )
            # Check user eligibility and tool authorization before checking OAuth.
            if not server._mcp_is_user_eligible(audience_user):
                return (
                    yield from self._mcp_post_tool_error(
                        tool_call,
                        _("Tool '%s' is not authorized in this conversation.") % name,
                    )
                )
            cred = (
                self.env["llm.mcp.user.credential"]
                .sudo()
                .search(
                    [
                        ("server_id", "=", server.id),
                        ("user_id", "=", self.env.uid),
                    ],
                    limit=1,
                )
            )
            effective_tools = self._get_effective_tools()
            tool_allowed_pre_auth = tool.active and (
                tool in effective_tools
                or tool.always_include in ("internal", "authenticated", "always")
                or tool in self.sudo().tool_ids
            )
            if not tool_allowed_pre_auth:
                return (
                    yield from self._mcp_post_tool_error(
                        tool_call,
                        _("Tool '%s' is not authorized in this conversation.") % name,
                    )
                )
            if not cred or cred.state != "connected":
                try:
                    _req, msg, event = self.env[
                        "llm.mcp.connection.request"
                    ]._request_connection(
                        thread=self,
                        server=server,
                        user=self.env.user,
                        source="intercept",
                        tool_call=tool_call,
                        tool=tool,
                        arguments=arguments,
                    )
                except (AccessError, UserError, ValidationError) as exc:
                    return (
                        yield from self._mcp_post_tool_error(
                            tool_call, str(exc.args[0] if exc.args else exc)
                        )
                    )
                if not odoo_tools.config["test_enable"]:
                    self.env.cr.commit()
                yield {"type": "message_create", "message": msg.to_store_format()}
                yield event
                return msg

        return (yield from super()._execute_tool_call(tool_call, assistant_message))

    def _mcp_handle_request_connection_tool(self, tool_call, arguments):
        audience_user = self._get_tool_audience_user()
        if audience_user.share or self.env.user.share:
            return (
                yield from self._mcp_post_tool_error(
                    tool_call,
                    _("Only internal users can request MCP plugin connections."),
                )
            )
        client_id = arguments.get("client_id")
        try:
            client_id = int(client_id)
        except (TypeError, ValueError):
            return (
                yield from self._mcp_post_tool_error(
                    tool_call, _("A valid integer client_id is required.")
                )
            )
        server = self.env["llm.mcp.server"].sudo().browse(client_id).exists()
        if not server or not server._mcp_is_user_eligible(self.env.user):
            return (
                yield from self._mcp_post_tool_error(
                    tool_call,
                    _("MCP plugin %s was not found or is not eligible for your account.")
                    % client_id,
                )
            )
        # If already connected, return immediately without prompting.
        status_info = server._mcp_user_plugin_status(self.env.user)
        if status_info["connection_state"] == "connected":
            return (
                yield from self._mcp_post_tool_completed(
                    tool_call,
                    "request_mcp_connection",
                    arguments,
                    {
                        "status": "already_connected",
                        "client_id": server.id,
                        "name": server.name,
                        "loaded_tool_count": status_info["loaded_tool_count"],
                    },
                )
            )
        try:
            _req, msg, event = self.env[
                "llm.mcp.connection.request"
            ]._request_connection(
                thread=self,
                server=server,
                user=self.env.user,
                source="tool_request",
                tool_call=tool_call,
                arguments=arguments,
            )
        except (AccessError, UserError, ValidationError) as exc:
            return (
                yield from self._mcp_post_tool_error(
                    tool_call, str(exc.args[0] if exc.args else exc)
                )
            )
        if not odoo_tools.config["test_enable"]:
            self.env.cr.commit()
        yield {"type": "message_create", "message": msg.to_store_format()}
        yield event
        return msg

    def _mcp_handle_install_plugin_tool(self, tool_call, arguments):
        audience_user = self._get_tool_audience_user()
        if audience_user.share or self.env.user.share:
            return (
                yield from self._mcp_post_tool_error(
                    tool_call,
                    _("Only internal users can install MCP plugins."),
                )
            )
        try:
            _req, msg, event = self.env["llm.mcp.install.request"]._propose_install(
                thread=self,
                user=self.env.user,
                spec=arguments,
                tool_call=tool_call,
            )
        except (AccessError, UserError, ValidationError) as exc:
            return (
                yield from self._mcp_post_tool_error(
                    tool_call, str(exc.args[0] if exc.args else exc)
                )
            )
        if not odoo_tools.config["test_enable"]:
            self.env.cr.commit()
        yield {"type": "message_create", "message": msg.to_store_format()}
        yield event
        return msg

    def generate_messages(self, last_message=None):
        ConnReq = self.env["llm.mcp.connection.request"]
        InstReq = self.env["llm.mcp.install.request"]
        updated = ConnReq._expire_overdue(self) | InstReq._expire_overdue(self)
        if last_message and last_message.llm_role == "user":
            updated |= ConnReq._open_for_thread(self)._deny_or_cancel(
                outcome="cancelled",
                reason=_("Cancelled because a new message was sent before connecting."),
            )
            updated |= InstReq._open_for_thread(self)._deny_or_cancel(
                outcome="cancelled",
                reason=_("Cancelled because a new message was sent before confirming."),
            )
        for message in updated:
            yield {"type": "message_update", "message": message.to_store_format()}
        return (yield from super().generate_messages(last_message))

    def _should_continue(self, last_message):
        if self.env["llm.mcp.connection.request"]._open_for_thread(self):
            return False
        if self.env["llm.mcp.install.request"]._open_for_thread(self):
            return False
        return super()._should_continue(last_message)
