import logging

from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from odoo import _, api, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class LLMTool(models.Model):
    _inherit = "llm.tool"

    @api.model
    def _get_mcp_server_config(self):
        Config = self.env["llm.mcp.server.config"].sudo()
        config_id = self.env.context.get("mcp_server_config_id")
        config = (
            Config.browse(config_id).exists()
            if config_id
            else Config.get_active_config()
        )
        return config.with_env(self.env)

    @api.model
    def get_mcp_tools_list(self, params=None):
        """Handle MCP tools/list request - return MCP ListToolsResult

        The search runs without sudo() so that the record rules defined on the
        ``category`` field decide which tools the bearer-authenticated user
        is allowed to see. The active MCP server config may further restrict
        the list to a selected subset.
        """
        config = self._get_mcp_server_config()
        exec_ctx = config._get_mcp_execution_context()
        exposed_tools = config.with_context(**exec_ctx).get_exposed_tools()
        mcp_tools = []

        for tool in exposed_tools:
            # Get tool definition as dict
            tool_definition = tool.with_context(**exec_ctx).get_tool_definition()
            # Convert to MCP Tool object
            mcp_tool = Tool(**tool_definition)
            mcp_tools.append(mcp_tool)

        return ListToolsResult(tools=mcp_tools)

    @api.model
    def execute_mcp_tool(self, params=None):
        """Handle MCP tools/call request - return MCP CallToolResult"""
        if not params:
            raise UserError(_("Missing parameters for tool call"))

        tool_name = params.get("name")
        if not tool_name:
            raise UserError(_("Missing tool name in parameters"))

        tool_arguments = params.get("arguments", {})

        config = self._get_mcp_server_config()
        exec_ctx = config._get_mcp_execution_context()
        scoped_self = self.with_context(**exec_ctx)

        # Find the tool by name
        tool = scoped_self.search(
            [("name", "=", tool_name), ("active", "=", True)], limit=1
        )
        if not tool or not config.with_context(**exec_ctx).is_tool_exposed(tool):
            raise UserError(_("Tool '%s' not found or inactive") % tool_name)

        try:
            # Execute the tool
            result = tool.with_context(**exec_ctx).execute(tool_arguments)

            # Return MCP CallToolResult
            content = [
                TextContent(type="text", text=str(result) if result is not None else "")
            ]
            return CallToolResult(content=content, isError=False)
        except Exception as e:
            _logger.exception(f"Error executing tool {tool_name}")
            # Return error result
            error_content = [
                TextContent(type="text", text=f"Tool execution failed: {str(e)}")
            ]
            return CallToolResult(content=error_content, isError=True)
