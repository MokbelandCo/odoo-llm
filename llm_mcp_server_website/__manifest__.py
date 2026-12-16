{
    "name": "LLM MCP Server Website Scope",
    "version": "19.0.1.0.0",
    "category": "Technical",
    "summary": "Optional website scope on MCP server configurations",
    "description": """
        Adds an optional Website Scope (website_id) to llm.mcp.server.config
        when both llm_mcp_server and website are installed.

        When configured, the MCP server injects its trusted website_id into the
        Odoo execution context for tool discovery and tool calls. When left
        empty, MCP requests explicitly run without a website filter.
    """,
    "author": "mokbelhealth inc.",
    "website": "https://github.com/MokbelandCo/odoo-llm",
    "license": "LGPL-3",
    "depends": ["llm_mcp_server", "website"],
    "data": [
        "views/llm_mcp_server_config_views.xml",
    ],
    "auto_install": True,
    "application": False,
    "installable": True,
}
