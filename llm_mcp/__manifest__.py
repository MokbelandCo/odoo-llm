{
    "name": "LLM MCP Client",
    "version": "17.0.1.5.0",
    "category": "Technical",
    "summary": "MCP client that imports tools from external Model Context Protocol servers",
    "description": """
        Model Context Protocol (MCP) Client for Odoo LLM

        Connect Odoo AI chat to external MCP-compliant servers that provide tool
        implementations. This is the inverse of llm_mcp_server (which exposes Odoo
        tools to Claude Desktop and other MCP hosts).

        Core Features:
        • Connect to external MCP servers over stdio or streamable HTTP
        • OAuth 2.1 (RFC 9728 discovery, PKCE, client credentials) or static Bearer tokens
        • Shared or per-user connection identity: per-user grants are encrypted,
          bound to the user who starts the chat, and never fall back to a shared token
        • Auto-discover and register tools exposed by those servers
        • Execute MCP tools from in-Odoo LLM conversations
        • Management UI for MCP server connections under LLM Configuration
    """,
    "author": "Apexive Solutions LLC",
    "website": "https://github.com/apexive/odoo-llm",
    "license": "LGPL-3",
    "depends": ["base", "mail", "bus", "llm", "llm_tool", "llm_thread", "llm_assistant"],
    "external_dependencies": {
        "python": ["requests"],
    },
    "data": [
        "security/llm_mcp_security.xml",
        "security/ir.model.access.csv",
        "data/b2b_portal_assets.xml",
        "views/llm_mcp_server_views.xml",
        "views/llm_tool_views.xml",
        "views/llm_menu_views.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "llm_mcp/static/src/services/llm_store_service_patch.js",
            "llm_mcp/static/src/components/llm_tool_message_patch.js",
            "llm_mcp/static/src/components/llm_tool_message_patch.xml",
        ],
    },
    "images": [
        "static/description/banner.jpeg",
        "static/description/mcp-diagram.png",
    ],
    "auto_install": False,
    "application": False,
    "installable": True,
}
