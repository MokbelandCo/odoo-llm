# LLM MCP Client

Connect in-Odoo AI assistants to **external** MCP servers and import their tools into `llm.tool`.

**Module Type:** Infrastructure (MCP Client)

This is the inverse of `llm_mcp_server`:

| Module                  | Role                                                                                                          |
| ----------------------- | ------------------------------------------------------------------------------------------------------------- |
| `llm_mcp` (this module) | Odoo is an MCP **client**. It starts an external stdio server and registers that server's tools for LLM chat. |
| `llm_mcp_server`        | Odoo is an MCP **server**. Claude Desktop / Cursor connect _to_ Odoo.                                         |

Upstream Apexive dropped `llm_mcp` from 18.0 as not-ready. This 17.0 module is a backport of the 16.0 client, adapted to the 17.0 `llm.tool` execute/schema APIs.

## Installation

```bash
odoo-bin -d your_db -i llm_mcp
```

Dependencies: `llm`, `llm_tool`, `llm_thread`.

## Configure a stdio MCP server

1. Open **LLM → Configuration → MCP Clients**
2. Create a server with transport **Standard IO**
3. Set **Command** (executable) and **Arguments** (for example a filesystem MCP server)
4. Click **Start Server** to initialize the protocol and import tools
5. Use **Refresh Tools** after the remote tool list changes

Imported tools appear on `llm.tool` with implementation **MCP Client** and can be attached to assistants like any other tool.

## Configure an HTTP MCP server (OAuth)

1. Open **LLM → Configuration → MCP Clients**
2. Create a server with transport **Streamable HTTP** and the remote `/mcp` URL
3. Choose authentication:
   - **None** for open servers
   - **Static Bearer Token** for API keys
   - **OAuth 2.1** for RFC 9728 discovery
4. For OAuth client credentials, set client ID and secret, then **Start Server**
5. For authorization code + PKCE, set the client ID and click **Authorize**

The client sends RFC 8707 `resource` on token requests and retries once after a `401` with `WWW-Authenticate: resource_metadata=...`.

## Shared or per-user authentication

**Authentication Scope** on an HTTP server decides whose identity the remote server sees.

| Scope                | Remote identity                                                                                       |
| -------------------- | ----------------------------------------------------------------------------------------------------- |
| **Shared** (default) | One token (static, client credentials, or one admin authorization) for every Odoo user and assistant. |
| **Per user**         | Each Odoo user connects their own account. Calls run as that user. There is no shared fallback.       |

Existing servers migrate to **Shared**. The form shows a warning in shared mode, because every user acts as the same remote account.

### Per-user setup (admin)

1. Set **Authentication Scope** to **Per user** and **Authentication** to **OAuth 2.1** with grant **Authorization Code + PKCE**, or to **Static Bearer Token** (each user then pastes their own token).
2. Set the scope (for MH Management: `mcp:tools`). Leave the client ID empty when the server supports dynamic client registration.
3. Optionally set **Tool Name Prefix** so remote tool names do not collide with local tools.
4. **User Connections** (admins only) lists each user's status, expiry and tool count. It never shows tokens. **Revoke** removes one user's grant and leaves the others connected.

### Per-user connect (each user)

**LLM → My MCP Connections** → open the server → **Connect My Account**. Odoo sends the browser to the remote login and consent page, then back to `/mcp/client/oauth/callback`. The authorization request:

- uses PKCE S256 and the RFC 8707 `resource` from the RFC 9728 protected-resource metadata;
- checks the metadata `resource` and the authorization server `issuer`, and requires HTTPS (loopback HTTP is allowed for local tests);
- stores a single-use `state` that expires after 10 minutes and is bound to the server, the Odoo user, and the browser session that started it. A replayed callback, a callback in another session, or one finished by another user is refused.

**Reconnect**, **Refresh My Tools** and **Disconnect My Account** act on the current user's grant only. Disconnect revokes the token at the remote server when it advertises a `revocation_endpoint` (RFC 7009).

Tokens are encrypted at rest (AES-GCM, key derived from `database.secret`, bound to the server and user). Encrypted fields belong to a group with no members, so not even administrators can read them over RPC. Errors and logs mask tokens.

When a token is rejected, the user gets a message saying what happened and to reconnect:

- an expired or revoked refresh token marks the grant **Expired**;
- `insufficient_scope` marks it **Error**;
- a plain `403` keeps the grant and reports the denial.

Refreshes are serialized per grant: concurrent requests share one refresh, and the rotated refresh token is committed on its own.

### Tools in per-user mode

Each grant keeps the list of tools that its remote identity can list (`tools/list` runs with that user's token). A global record rule shows a per-user `llm.tool` only to users whose grant lists it. Execution checks that list again and refreshes it once before refusing. HTTP sessions are cached per grant.

### Actor propagation (chat and background jobs)

A per-user call runs as the Odoo user who started it. The user must be proven, or the call fails closed:

- In a browser request, the session user is the actor. `/llm/thread/generate` also adds a signed actor token (`llm_mcp_actor`, HMAC, `llm_mcp.actor_token_ttl` seconds, default 3600) to the context.
- For work that continues without a request (queue job, cron, thread pool), capture the actor in the user's request and pass the context on:

  ```python
  ctx = env["llm.mcp.server"]._mcp_actor_context()  # in the user's request
  # later, in the worker (superuser or the same user):
  thread.with_context(**ctx).generate(message)
  ```

  A worker running as a different, non-superuser user, an expired token, or a token without a request is rejected.

### Related work

The MH Management side (Odoo 19 `llm_mcp_server` OAuth: authorization code + PKCE, DCR, refresh rotation, revocation) is tracked in mh-1521. This client follows the public metadata of `https://www.mokbelhealth.com/mcp` (resource, scope `mcp:tools`, S256, DCR, revocation). A live MH Management E2E run is still pending test identities; `scripts/mh1523_mcp_smoke/` in `mokbelhealth_docker` runs the same E2E against a local Odoo 19 fixture.

This module is the outbound client. The inbound server (`llm_mcp_server`) is unchanged.

## Odoo 17 notes

- Views use Odoo 17 modifiers (`invisible=`, `<tree>`, `oe_chatter`) rather than 16.0 `attrs`.
- `llm.tool.execute()` validates arguments from the Python method signature. MCP tools skip that path and send JSON arguments to the remote server.
- Client protocol version is `2025-03-26` (16.0 sent `0.1.0`, which current MCP SDKs reject).
- Child processes are stopped on **Stop Server** and on unlink.
