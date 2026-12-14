def migrate(cr, version):
    """Existing MCP clients keep their single shared identity."""
    if not version:
        return
    cr.execute(
        "UPDATE llm_mcp_server SET auth_scope = 'shared' WHERE auth_scope IS NULL"
    )
    cr.execute(
        """
        UPDATE llm_tool
           SET mcp_remote_name = name
         WHERE mcp_server_id IS NOT NULL
           AND mcp_remote_name IS NULL
        """
    )
    # Pending authorization requests now live in llm.mcp.oauth.state, bound to
    # a user and session. Old server-level state/verifier values are unusable.
    cr.execute(
        """
        UPDATE llm_mcp_server
           SET oauth_state = NULL,
               oauth_code_verifier = NULL
         WHERE oauth_state IS NOT NULL OR oauth_code_verifier IS NOT NULL
        """
    )
