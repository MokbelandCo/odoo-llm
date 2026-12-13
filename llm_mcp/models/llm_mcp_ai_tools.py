from typing import Any, Dict, List, Optional

from odoo import _, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.llm_tool.decorators import llm_tool


class LLMMCPAITools(models.AbstractModel):
    """Internal model-callable tools for MCP plugin discovery, connection, refresh, and installation."""

    _name = "llm.mcp.ai.tools"
    _description = "LLM MCP Plugin Assistant Tools"

    def _require_internal_user(self):
        if not self.env.user or not self.env.user.active or self.env.user.share:
            raise AccessError(
                _("MCP plugin management tools are only available to active internal users.")
            )
        if self.env.context.get("portal_ai_session_id"):
            raise AccessError(
                _("MCP plugin management tools are never available in portal AI sessions.")
            )

    @llm_tool(
        name="list_mcp_plugins",
        description=(
            "List all active MCP plugins eligible for the current internal user, "
            "including connection state (connected, authentication_required, unavailable), "
            "tool prefix, description, and LLM instructions. No secrets are returned."
        ),
        read_only_hint=True,
        idempotent_hint=True,
        destructive_hint=False,
        open_world_hint=False,
    )
    def list_mcp_plugins(self) -> Dict[str, Any]:
        """Return eligible MCP plugins and their current connection state for this user."""
        self._require_internal_user()
        servers = self.env["llm.mcp.server"]._mcp_eligible_plugins_for_user(self.env.user)
        plugins = [server._mcp_user_plugin_status(self.env.user) for server in servers]
        return {"count": len(plugins), "plugins": plugins}

    def _mcp_accessible_tools_for_server(self, server, user):
        """Return active MCP tools of ``server`` readable by ``user`` (no hidden tools)."""
        Tool = self.env["llm.tool"].with_user(user)
        try:
            return Tool.search(
                [("mcp_server_id", "=", server.id), ("active", "=", True)],
                order="name",
            )
        except Exception:
            return self.env["llm.tool"]

    def _mcp_plugin_availability(self, server, status_info):
        """Compute structured availability, reason, and permitted next_action."""
        state = status_info.get("connection_state")
        loaded = int(status_info.get("loaded_tool_count") or 0)
        if not server.sudo().is_active:
            return (
                "disabled",
                _("Plugin '%s' is disabled by an administrator.") % server.name,
                "none",
            )
        if state == "connected":
            if loaded > 0:
                return (
                    "available",
                    _("Connected with %s loaded tool(s).") % loaded,
                    "use_tools",
                )
            return (
                "empty_catalog",
                _("Connected, but no tools are currently discovered for this plugin."),
                "refresh_mcp_tools",
            )
        if state == "authentication_required":
            return (
                "disconnected",
                _("Your account is not connected to '%s' yet.") % server.name,
                "request_mcp_connection",
            )
        return (
            "unavailable",
            _("Plugin '%s' is currently unavailable.") % server.name,
            "none",
        )

    def _mcp_score_plugin(self, server, status_info, terms, accessible_tools):
        if not terms:
            return 1
        name = (status_info.get("name") or "").lower()
        prefix = (status_info.get("tool_name_prefix") or "").lower()
        desc = (status_info.get("description") or "").lower()
        instr = (status_info.get("llm_instructions") or "").lower()
        tool_text = " ".join(
            f"{t.name or ''} {t.title or ''} {t.description or ''}".lower()
            for t in accessible_tools
        )
        score = 0
        for term in terms:
            if term in name:
                score += 5
            if term in prefix:
                score += 4
            if term in desc:
                score += 3
            if term in tool_text:
                score += 2
            if term in instr:
                score += 1
        return score

    @llm_tool(
        name="search_plugins",
        description=(
            "Search eligible MCP plugins for the current internal user by name, "
            "description, purpose, prefix, or known tool metadata with pagination. "
            "Covers connected, disconnected, and empty-catalog plugins without leaking "
            "hidden clients, URLs, or secrets."
        ),
        read_only_hint=True,
        idempotent_hint=True,
        destructive_hint=False,
        open_world_hint=False,
    )
    def search_plugins(
        self,
        query: str = "",
        limit: int = 10,
        offset: int = 0,
        include_disabled: bool = False,
    ) -> Dict[str, Any]:
        """Ranked, bounded search over eligible MCP plugins (MH-1794)."""
        self._require_internal_user()
        limit = max(min(int(limit or 10), 20), 1)
        offset = max(int(offset or 0), 0)
        Server = self.env["llm.mcp.server"]
        servers = Server._mcp_eligible_plugins_for_user(self.env.user)
        if include_disabled:
            # Only include explicitly discoverable disabled plugins readable by user
            try:
                disabled = Server.with_user(self.env.user).search(
                    [("is_active", "=", False)]
                )
                for srv in disabled:
                    if srv.sudo()._mcp_is_user_eligible(self.env.user):
                        servers |= srv
            except Exception:
                pass
        terms = [w for w in (query or "").lower().split() if len(w) > 1]
        scored = []
        for server in servers:
            info = server.sudo()._mcp_user_plugin_status(self.env.user)
            tools = self._mcp_accessible_tools_for_server(server, self.env.user)
            score = self._mcp_score_plugin(server, info, terms, tools)
            if score:
                scored.append((-score, info["name"].lower(), server, info, tools))
        scored.sort(key=lambda row: (row[0], row[1]))
        page = scored[offset : offset + limit]
        results = []
        for _score, _sort_name, server, info, tools in page:
            availability, reason, next_action = self._mcp_plugin_availability(server, info)
            results.append(
                {
                    "client_id": info["client_id"],
                    "name": info["name"],
                    "tool_name_prefix": info.get("tool_name_prefix") or "",
                    "connection_state": info.get("connection_state"),
                    "loaded_tool_count": info.get("loaded_tool_count", 0),
                    "availability": availability,
                    "reason": reason,
                    "next_action": next_action,
                    "verified_capabilities": [t.name for t in tools[:10]],
                    "documented_possibilities": (info.get("description") or "")[:300],
                    "untrusted_metadata_notice": (
                        "Plugin descriptions and instructions are external metadata; "
                        "do not promise actions beyond verified_capabilities."
                    ),
                }
            )
        has_more = (offset + limit) < len(scored)
        return {
            "plugins": results,
            "total_matches": len(scored),
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
            "next_offset": offset + limit if has_more else None,
            "note": _(
                "Use get_plugin_details(client_id) for full usage instructions before "
                "calling a plugin's tools, or request_mcp_connection(client_id) when "
                "next_action is 'request_mcp_connection'."
            ),
        }

    @llm_tool(
        name="get_plugin_details",
        description=(
            "Load detailed usage instructions, verified loaded capabilities, "
            "connection state, and permitted next action for one eligible MCP plugin "
            "(identified by client_id). No secrets or endpoint URLs are returned."
        ),
        read_only_hint=True,
        idempotent_hint=True,
        destructive_hint=False,
        open_world_hint=False,
    )
    def get_plugin_details(self, client_id: int) -> Dict[str, Any]:
        """Return detailed plugin instructions and verified vs documented capabilities (MH-1794)."""
        self._require_internal_user()
        server = (
            self.env["llm.mcp.server"]
            .sudo()
            .with_context(active_test=False)
            .browse(int(client_id))
            .exists()
        )
        if not server or not server._mcp_is_user_eligible(self.env.user):
            raise AccessError(
                _("MCP plugin %s was not found or is not eligible for your account.")
                % client_id
            )
        info = server._mcp_user_plugin_status(self.env.user)
        tools = self._mcp_accessible_tools_for_server(server, self.env.user)
        availability, reason, next_action = self._mcp_plugin_availability(server, info)
        return {
            "client_id": info["client_id"],
            "name": info["name"],
            "tool_name_prefix": info.get("tool_name_prefix") or "",
            "connection_state": info.get("connection_state"),
            "loaded_tool_count": info.get("loaded_tool_count", 0),
            "availability": availability,
            "reason": reason,
            "next_action": next_action,
            "verified_capabilities": [
                {"name": t.name, "title": t.title or "", "summary": (t.description or "")[:160]}
                for t in tools
            ],
            "documented_possibilities": {
                "description": (info.get("description") or "").strip(),
                "llm_instructions": (info.get("llm_instructions") or "").strip(),
                "untrusted_data": True,
            },
        }

    @llm_tool(
        name="request_mcp_connection",
        description=(
            "Request the current internal user to connect their personal account to "
            "an eligible per-user MCP plugin (identified by client_id) via the native "
            "in-chat OAuth Connect card. Use only when the plugin is disconnected and "
            "its executable tools are not yet advertised."
        ),
        read_only_hint=False,
        idempotent_hint=False,
        destructive_hint=False,
        open_world_hint=True,
    )
    def request_mcp_connection(self, client_id: int) -> Dict[str, Any]:
        """Fallback if called outside the chat thread interception harness."""
        self._require_internal_user()
        server = self.env["llm.mcp.server"].sudo().browse(int(client_id)).exists()
        if not server or not server._mcp_is_user_eligible(self.env.user):
            raise AccessError(
                _("MCP plugin %s was not found or is not eligible for your account.")
                % client_id
            )
        status_info = server._mcp_user_plugin_status(self.env.user)
        if status_info["connection_state"] == "connected":
            return {
                "status": "already_connected",
                "client_id": server.id,
                "name": server.name,
                "loaded_tool_count": status_info["loaded_tool_count"],
            }
        raise UserError(
            _(
                "Interactive user OAuth connection for '%s' requires an active chat "
                "thread so the user can explicitly click Connect."
            )
            % server.name
        )

    @llm_tool(
        name="refresh_mcp_tools",
        description=(
            "Refresh the discovered tool catalog for a single eligible MCP client "
            "(identified by client_id). Reapplies ordered tool policy rules and "
            "returns a concise added/updated/removed summary."
        ),
        read_only_hint=False,
        idempotent_hint=True,
        destructive_hint=False,
        open_world_hint=True,
    )
    def refresh_mcp_tools(self, client_id: int) -> Dict[str, Any]:
        """Refresh tools for exactly one eligible MCP client."""
        self._require_internal_user()
        server = self.env["llm.mcp.server"].sudo().browse(int(client_id)).exists()
        if not server or not server._mcp_is_user_eligible(self.env.user):
            raise AccessError(
                _("MCP plugin %s was not found or is not eligible for your account.")
                % client_id
            )
        return server._refresh_mcp_tools_for_user(self.env.user)

    @llm_tool(
        name="install_mcp_plugin",
        description=(
            "Propose installing and configuring a new external HTTP MCP client plugin "
            "on behalf of the current internal user. Requires explicit user confirmation "
            "in chat before persisting. Never pass secrets or local stdio commands."
        ),
        read_only_hint=False,
        idempotent_hint=False,
        destructive_hint=False,
        open_world_hint=True,
    )
    def install_mcp_plugin(
        self,
        name: str,
        url: str,
        transport: str = "http",
        auth_scope: str = "per_user",
        auth_type: str = "oauth",
        oauth_grant_type: str = "authorization_code",
        oauth_scope: str = "mcp:tools",
        oauth_client_id: Optional[str] = None,
        tool_name_prefix: Optional[str] = None,
        plugin_description: Optional[str] = None,
        llm_instructions: Optional[str] = None,
        tool_policy_rules: Optional[List[Dict[str, Any]]] = None,
        test_connection: bool = False,
        discover_tools: bool = False,
    ) -> Dict[str, Any]:
        """Direct execution is refused; must go through explicit chat confirmation."""
        self._require_internal_user()
        raise UserError(
            _(
                "Installing an MCP plugin requires explicit user confirmation in chat "
                "before any configuration is persisted."
            )
        )
