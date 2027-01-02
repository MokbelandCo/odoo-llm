17.0.1.7.0 (2027-01-02)
~~~~~~~~~~~~~~~~~~~~~~~

* [FIX] A remote result that is not JSON data becomes a safe tool error, also
  when the call resumes after the user connects

17.0.1.2.0 (2026-12-05)
~~~~~~~~~~~~~~~~~~~~~~~

* [ADD] Authentication scope on HTTP servers: Shared (default, existing servers) or Per user
* [ADD] Per-user OAuth (authorization code + PKCE) and personal Bearer grants, encrypted at rest
* [ADD] Single-use OAuth state bound to server, user and browser session
* [ADD] Per-user tool discovery and visibility, HTTP sessions cached per grant
* [ADD] Signed actor propagation from chat requests to background work, failing closed
* [ADD] My MCP Connections menu, admin User Connections tab with Revoke
* [IMP] Serialized per-user refresh with rotated tokens committed on their own

17.0.1.1.0 (2026-09-09)
~~~~~~~~~~~~~~~~~~~~~~~

* [ADD] Streamable HTTP transport for remote MCP servers
* [ADD] OAuth 2.1 client support: protected-resource discovery, client credentials,
  authorization code + PKCE, token refresh, and static Bearer tokens

17.0.1.0.0 (2026-09-06)
~~~~~~~~~~~~~~~~~~~~~~~

* [ADD] Ported MCP client from Apexive 16.0 ``llm_mcp`` onto the 17.0 tool stack
* [IMP] Odoo 17 view modifiers, chatter, and ``<tree>`` syntax
* [IMP] Negotiate MCP protocol ``2025-03-26`` instead of legacy ``0.1.0``
* [IMP] Skip pydantic-from-signature validation for remote MCP tools
* [IMP] Stop stdio processes on unlink / stop, and skip registry restart during tests
* [ADD] Integration tests against a local mock MCP stdio server
