import re
import uuid
from urllib.parse import urlparse

from jinja2 import Template
from mcp.types import (
    LATEST_PROTOCOL_VERSION,
    Implementation,
    InitializeResult,
    ServerCapabilities,
    ToolsCapability,
)

from odoo import api, fields, models
from odoo.exceptions import ValidationError

from ..oauth import MCP_OAUTH_SCOPE, canonical_resource_uri

API_KEY_PLACEHOLDER = "YOUR_API_KEY"

# Claude mcp-remote server config (shared by Claude Desktop and Claude Code)
CLAUDE_SERVER_CONFIG_TEMPLATE = Template("""{
  "type": "stdio",
  "command": "npx",
  "args": [
    "-y",
    "mcp-remote",
    "{{ mcp_url }}",
    "--header",
    "Authorization: Bearer {{ api_key }}"
  ],
  "env": { "MCP_TRANSPORT": "streamable-http" }
}""")

# Configuration Templates by client type
CLIENT_CONFIG_TEMPLATES = {
    "claude_desktop": Template("""{
  "mcpServers": {
    "{{ client_name }}": {{ server_config }}
  }
}"""),
    "claude_code": Template(
        "claude mcp add-json {{ client_name }} '{{ server_config }}'"
    ),
    "codex": Template("""experimental_use_rmcp_client = true

[mcp_servers.{{ client_name }}]
url = "{{ mcp_url }}"
http_headers.Authorization = "Bearer {{ api_key }}"
"""),
}


class LLMMCPServerConfig(models.Model):
    _name = "llm.mcp.server.config"
    _description = "MCP Server Configuration"
    _inherit = ["mail.thread"]
    _sql_constraints = [
        (
            "endpoint_path_unique",
            "UNIQUE(endpoint_path)",
            "Each MCP Server configuration must have a unique endpoint path.",
        ),
    ]

    name = fields.Char(
        string="Server Name",
        required=True,
        default="Odoo LLM MCP Server",
        tracking=True,
    )
    version = fields.Char(
        string="Server Version",
        required=True,
        default="1.0.0",
        tracking=True,
    )
    latest_protocol_version = fields.Char(
        string="Latest Protocol Version",
        required=True,
        help="The latest/default protocol version this server supports",
        tracking=True,
    )
    supported_protocol_versions = fields.Json(
        string="Supported Protocol Versions",
        required=False,
        help="List of additional MCP protocol versions this server supports (excluding latest) in json array[str]",
    )
    all_supported_protocol_versions = fields.Json(
        string="All Supported Protocol Versions",
        compute="_compute_all_supported_protocol_versions",
        help="Complete list of all protocol versions (supported + latest)",
        store=False,
    )
    active = fields.Boolean(
        string="Active",
        default=True,
        tracking=True,
    )
    external_url = fields.Char(
        string="External URL",
        help="External URL that Letta can reach (e.g., http://host.docker.internal:8069 for Docker). "
        "Leave empty to auto-detect from web.base.url",
        tracking=True,
    )
    endpoint_path = fields.Char(
        string="Endpoint Path",
        required=True,
        default=lambda self: f"/mcp/{uuid.uuid4().hex[:8]}",
        tracking=True,
        help="Unique URL path served by this configuration. Use /mcp for the "
        "legacy/default endpoint, or /mcp/<name> for additional servers.",
    )
    client_name = fields.Char(
        string="Client Name",
        help="Name used to identify this MCP server in client configurations "
        "(e.g. Claude Desktop, Claude Code, Codex). "
        "Leave empty to auto-generate from the server URL.",
        tracking=True,
    )

    oauth_enabled = fields.Boolean(
        string="OAuth 2.1",
        default=True,
        tracking=True,
        help="Advertise Protected Resource Metadata and accept OAuth access tokens "
        "in addition to Odoo API keys.",
    )
    authentication_policy = fields.Selection(
        [
            ("protected", "Protected MCP Endpoint"),
            ("operations", "Protected Operations Only"),
        ],
        string="Authentication Policy",
        default="protected",
        required=True,
        tracking=True,
        help="Protected MCP Endpoint requires Bearer authentication before MCP "
        "initialization and is recommended for private servers. Protected Operations "
        "Only allows anonymous initialization, notifications, and ping, then requires "
        "authentication for tools and every other MCP method.",
    )
    allow_api_key = fields.Boolean(
        string="Allow API Keys",
        default=True,
        tracking=True,
        help="Accept Odoo user API keys as Bearer tokens (existing MCP clients).",
    )
    oauth_issuer_url = fields.Char(
        string="Authorization Server URL",
        help="Issuer URL advertised to MCP clients. Leave empty to use this Odoo "
        "database as the authorization server.",
        tracking=True,
    )

    # MCP Server Mode Configuration
    mode = fields.Selection(
        [
            ("stateless", "Stateless Mode"),
            ("stateful", "Stateful Mode"),
        ],
        default="stateful",
        required=True,
        tracking=True,
        help="Server operation mode",
    )

    tool_mode = fields.Selection(
        [
            ("all", "All Tools"),
            ("selected", "Selected Tools"),
        ],
        string="Exposed Tools",
        default="all",
        required=True,
        tracking=True,
        help="All: expose every active llm.tool the authenticated user can access. "
        "Selected: expose only the tools listed below (still subject to record rules).",
    )
    tool_ids = fields.Many2many(
        "llm.tool",
        "llm_mcp_server_config_tool_rel",
        "config_id",
        "tool_id",
        string="Tools",
        help="Tools this MCP server exposes when Exposed Tools is set to Selected.",
    )

    @api.constrains("endpoint_path")
    def _check_endpoint_path(self):
        for config in self:
            if not re.fullmatch(
                r"/mcp(?:/[a-z0-9][a-z0-9_-]*)?", config.endpoint_path or ""
            ):
                raise ValidationError(
                    "Endpoint Path must be /mcp or /mcp/<name>, using lowercase "
                    "letters, numbers, underscores, or hyphens."
                )
            if config.endpoint_path in ("/mcp/health", "/mcp/oauth"):
                raise ValidationError(
                    "The endpoint names 'health' and 'oauth' are reserved."
                )

    @api.constrains("authentication_policy", "oauth_enabled", "allow_api_key")
    def _check_protected_authentication_mechanism(self):
        for config in self:
            if (
                config.authentication_policy == "protected"
                and not config.oauth_enabled
                and not config.allow_api_key
            ):
                raise ValidationError(
                    "Protected MCP Endpoint requires OAuth 2.1 or API-key "
                    "authentication to be enabled."
                )

    @api.model
    def get_config_for_request(self, path=None):
        """Resolve the active server config addressed by an HTTP request path."""
        if path is None:
            from odoo.http import request

            path = request.httprequest.path
        endpoint_path = (path or "").rstrip("/") or "/"
        config = self.search(
            [("active", "=", True), ("endpoint_path", "=", endpoint_path)],
            limit=1,
        )
        if not config:
            raise ValidationError(
                f"No active MCP Server configuration serves '{endpoint_path}'."
            )
        return config

    @api.model
    def get_config_for_resource(self, resource=None):
        """Resolve an active config from an OAuth resource URL."""
        if not resource:
            return self.get_active_config()
        path = urlparse(resource).path
        return self.get_config_for_request(path)

    @api.model
    def get_active_config(self):
        """Compatibility helper returning the active config at ``/mcp``.

        Raises when that endpoint is missing. Do not use as a field default:
        Odoo evaluates defaults while initializing new required columns
        during module upgrade, before XML data is loaded.
        """
        config = self.search(
            [("active", "=", True), ("endpoint_path", "=", "/mcp")],
            limit=1,
        )
        if not config:
            raise ValidationError(
                "No active MCP Server configuration serves the legacy /mcp endpoint."
            )
        return config

    def get_exposed_tools(self):
        """Return active ``llm.tool`` records this config may advertise or execute.

        Config metadata is read with sudo() so portal/limited users do not need
        read access to ``llm.mcp.server.config``, while ``llm.tool`` search runs
        strictly without sudo() so ``llm.tool`` ACLs and record rules still apply.
        """
        self.ensure_one()
        config_sudo = self.sudo()
        Tool = self.env["llm.tool"]
        domain = [("active", "=", True)]
        if config_sudo.tool_mode == "selected":
            allowed_ids = config_sudo.tool_ids.ids
            if not allowed_ids:
                return Tool.browse()
            domain.append(("id", "in", allowed_ids))
        return Tool.search(domain)

    def is_tool_exposed(self, tool):
        """Whether ``tool`` is allowed by this config's exposure setting."""
        self.ensure_one()
        if not tool or not tool.active:
            return False
        config_sudo = self.sudo()
        if config_sudo.tool_mode == "all":
            return True
        return tool.id in config_sudo.tool_ids.ids

    def _get_mcp_execution_context(self):
        """Return trusted server-side context overrides for MCP tool discovery/calls.

        Explicitly sets ``website_id=False`` so headless MCP requests never
        inherit an HTTP host website when no website scope is configured.
        Website integration modules override this to inject a validated
        server-configured ``website_id``.
        """
        self.ensure_one()
        return {
            "mcp_server_config_id": self.id,
            "website_id": False,
        }

    def get_base_url(self):
        """Public origin used in OAuth metadata (no trailing slash)."""
        self.ensure_one()
        if self.external_url:
            return self.external_url.rstrip("/")
        return (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("web.base.url", "http://localhost:8069")
            .rstrip("/")
        )

    def get_mcp_server_url(self):
        """Get the MCP server URL that external clients can reach"""
        self.ensure_one()
        return f"{self.get_base_url()}{self.endpoint_path}"

    def get_oauth_issuer(self):
        self.ensure_one()
        if self.oauth_issuer_url:
            return self.oauth_issuer_url.rstrip("/")
        return self.get_base_url()

    @api.model
    def get_oauth_brand_name(self):
        """Product name shown on the MCP OAuth consent screen.

        Override this method to rebrand the consent page.
        """
        return "Odoo"

    def get_resource_metadata_url(self):
        """RFC 9728 path-aware protected resource metadata URL."""
        self.ensure_one()
        return (
            f"{self.get_base_url()}/.well-known/oauth-protected-resource"
            f"{self.endpoint_path}"
        )

    def get_protected_resource_metadata(self):
        self.ensure_one()
        resource = canonical_resource_uri(self.get_mcp_server_url())
        return {
            "resource": resource,
            "authorization_servers": [self.get_oauth_issuer()],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [MCP_OAUTH_SCOPE],
            "resource_documentation": f"{self.get_mcp_server_url()}/health",
        }

    def get_authorization_server_metadata(self):
        self.ensure_one()
        issuer = self.get_oauth_issuer()
        return {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/mcp/oauth/authorize",
            "token_endpoint": f"{issuer}/mcp/oauth/token",
            "registration_endpoint": f"{issuer}/mcp/oauth/register",
            "revocation_endpoint": f"{issuer}/mcp/oauth/revoke",
            "introspection_endpoint": f"{issuer}/mcp/oauth/introspect",
            "scopes_supported": [MCP_OAUTH_SCOPE],
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": [
                "authorization_code",
                "refresh_token",
                "client_credentials",
            ],
            "token_endpoint_auth_methods_supported": [
                "client_secret_basic",
                "client_secret_post",
                "none",
            ],
            "code_challenge_methods_supported": ["S256"],
            "revocation_endpoint_auth_methods_supported": [
                "client_secret_basic",
                "client_secret_post",
                "none",
            ],
            "introspection_endpoint_auth_methods_supported": [
                "client_secret_basic",
                "client_secret_post",
                "none",
            ],
        }

    def negotiate_protocol_version(self, requested_version=None):
        """Return a supported protocol version without claiming unsupported behavior."""
        if requested_version and self.is_protocol_version_supported(requested_version):
            return requested_version
        return self.get_default_protocol_version()

    def handle_initialize_request(self, client_info=None, protocol_version=None):
        """Handle MCP initialize request - return MCP InitializeResult"""
        server_info = Implementation(name=self.name, version=self.version)
        negotiated_version = self.negotiate_protocol_version(protocol_version)

        return InitializeResult(
            protocolVersion=negotiated_version,
            capabilities=self._get_server_capabilities(),
            serverInfo=server_info,
        )

    def _get_server_capabilities(self):
        """Get server capabilities based on configuration"""
        capabilities = ServerCapabilities(tools=ToolsCapability(listChanged=False))
        return capabilities

    @api.depends("latest_protocol_version", "supported_protocol_versions")
    def _compute_all_supported_protocol_versions(self):
        """Compute all supported protocol versions (supported + latest)"""
        for record in self:
            all_versions = []
            if record.latest_protocol_version:
                all_versions.append(record.latest_protocol_version)
            if record.supported_protocol_versions:
                all_versions.extend(record.supported_protocol_versions)
            # Remove duplicates while preserving order
            record.all_supported_protocol_versions = list(dict.fromkeys(all_versions))

    def is_protocol_version_supported(self, version):
        """Check if protocol version is supported"""
        if not version:
            return False
        return version in (self.all_supported_protocol_versions or [])

    def get_supported_versions_string(self):
        """Get comma-separated string of supported versions for error messages"""
        if not self.all_supported_protocol_versions:
            return "None configured"
        return ", ".join(self.all_supported_protocol_versions)

    def get_default_protocol_version(self):
        """Get the default protocol version (latest)"""
        return self.latest_protocol_version

    def get_health_status_data(self):
        """Get health status data - return plain dict"""
        return {
            "status": "healthy",
            "server": self.name,
            "endpoint": self.get_mcp_server_url(),
            "version": self.version,
            "mode": self.mode,
            "default_protocol_version": self.get_default_protocol_version(),
            "supported_protocol_versions": self.all_supported_protocol_versions,
            "authentication_policy": self.authentication_policy,
            "oauth_enabled": self.oauth_enabled,
            "allow_api_key": self.allow_api_key,
            "tool_mode": self.tool_mode,
            "authorization_server": self.get_oauth_issuer()
            if self.oauth_enabled
            else None,
            "mcp_sdk_protocol_version": LATEST_PROTOCOL_VERSION,
        }

    def action_new_mcp_key(self):
        """Open the MCP key creation wizard."""
        return {
            "type": "ir.actions.act_window",
            "res_model": "res.users.apikeys.description",
            "name": "New MCP Key",
            "views": [(False, "form")],
            "target": "new",
            "context": {
                "is_mcp_key": True,
                "mcp_server_config_id": self.id,
                "default_name": "MCP Key",
            },
        }

    # Client Configuration Fields (computed with placeholder)
    config_claude_desktop = fields.Text(
        string="Claude Desktop Config",
        compute="_compute_client_configs",
        help="Ready-to-use configuration for Claude Desktop",
    )
    config_claude_code = fields.Text(
        string="Claude Code Config",
        compute="_compute_client_configs",
        help="Ready-to-use command for Claude Code",
    )
    config_codex = fields.Text(
        string="Codex Config",
        compute="_compute_client_configs",
        help="Ready-to-use configuration for Codex CLI",
    )

    @api.depends("external_url", "endpoint_path", "client_name")
    def _compute_client_configs(self):
        """Compute client configuration snippets with placeholder API key."""
        for record in self:
            configs = record.generate_client_configs()
            record.config_claude_desktop = configs["claude_desktop"]
            record.config_claude_code = configs["claude_code"]
            record.config_codex = configs["codex"]

    def _get_client_name(self):
        """Get the client name for MCP configurations.

        Returns the user-set client_name if present, otherwise
        auto-generates a slug from the hostname and database name.
        """
        self.ensure_one()
        if self.client_name:
            return self.client_name
        mcp_url = self.get_mcp_server_url()
        dbname = self.env.cr.dbname
        return self._slugify_mcp_url(mcp_url, dbname)

    @staticmethod
    def _slugify_mcp_url(url, dbname=""):
        """Generate a slug from the MCP server URL and database name.

        Format: odoo-{hostname}-{dbname}
        Localhost / 127.x addresses are normalized to "localhost".
        """
        parsed = urlparse(url)
        hostname = parsed.hostname or "localhost"

        if hostname in ("localhost", "0.0.0.0") or hostname.startswith("127."):
            hostname = "localhost"

        host_slug = re.sub(r"[^a-z0-9]+", "-", hostname.lower()).strip("-")
        db_slug = (
            re.sub(r"[^a-z0-9]+", "-", dbname.lower()).strip("-") if dbname else ""
        )

        parts = ["odoo", host_slug]
        if db_slug:
            parts.append(db_slug)
        return "-".join(parts)

    def generate_client_configs(self, api_key=None):
        """Generate configuration snippets for each MCP client.

        Args:
            api_key: The API key to use. If None, uses API_KEY_PLACEHOLDER.

        Returns:
            dict with config strings for each client type
        """
        self.ensure_one()
        key = api_key or API_KEY_PLACEHOLDER
        mcp_url = self.get_mcp_server_url()
        client_name = self._get_client_name()

        # Render Claude server config (shared by Claude Desktop and Claude Code)
        server_config = CLAUDE_SERVER_CONFIG_TEMPLATE.render(
            mcp_url=mcp_url, api_key=key
        )

        template_vars = {
            "mcp_url": mcp_url,
            "api_key": key,
            "server_config": server_config,
            "client_name": client_name,
        }

        return {
            client: template.render(**template_vars)
            for client, template in CLIENT_CONFIG_TEMPLATES.items()
        }
