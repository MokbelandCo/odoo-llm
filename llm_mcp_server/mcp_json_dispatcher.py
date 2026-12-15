"""
Custom MCP Dispatcher for handling MCP-specific JSON-RPC requirements
"""

from __future__ import annotations

import logging

import werkzeug.exceptions
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
)

from odoo.http import JsonRPCDispatcher, request

_logger = logging.getLogger(__name__)

# MCP Constants
MCP_SESSION_ID_HEADER = "Mcp-Session-Id"
MCP_PROTOCOL_VERSION_HEADER = "Mcp-Protocol-Version"

# In operations-only mode, MCP methods are protected unless explicitly listed
# here. This fail-closed allowlist prevents future capabilities from becoming
# anonymously accessible by accident.
PUBLIC_MCP_METHODS = frozenset(
    {
        "initialize",
        "notifications/initialized",
        "ping",
    }
)


class MCPError(Exception):
    """Enhanced MCP exception with both JSON-RPC and HTTP status codes"""

    def __init__(
        self, message: str, code: int = INTERNAL_ERROR, http_status: int = 200
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


class MCPSessionError(MCPError):
    """Session-related errors (typically HTTP 404/400)"""

    def __init__(self, message: str = "Session error", http_status: int = 404):
        super().__init__(message, INVALID_REQUEST, http_status)


class MCPProtocolError(MCPError):
    """Protocol validation errors (typically HTTP 400)"""

    def __init__(self, message: str = "Protocol error", http_status: int = 400):
        super().__init__(message, INVALID_REQUEST, http_status)


class MCPParseError(MCPError):
    """JSON parsing errors"""

    def __init__(self, message: str = "Parse error"):
        super().__init__(message, PARSE_ERROR, 400)


class MCPMethodNotFoundError(MCPError):
    """Method not found errors"""

    def __init__(self, method: str):
        message = f"Method not found: {method}"
        super().__init__(message, METHOD_NOT_FOUND)


class MCPInvalidParamsError(MCPError):
    """Invalid parameters errors"""

    def __init__(self, message: str = "Invalid parameters"):
        super().__init__(message, INVALID_PARAMS)


class MCPJsonRPCDispatcher(JsonRPCDispatcher):
    """
    Custom dispatcher for MCP (Model Context Protocol) that extends JSON-RPC
    with MCP-specific error handling, custom HTTP status codes, and protocol headers.
    """

    routing_type = "mcp_json"

    def dispatch(self, endpoint, args):
        """
        Hybrid approach: peek at JSON for MCP validation, then let parent handle dispatch.
        """
        config = request.env["llm.mcp.server.config"].sudo().get_config_for_request()
        method = None
        try:
            jsonrequest = self.request.get_json_data()
            method = jsonrequest.get("method")
            session_id = request.httprequest.headers.get(MCP_SESSION_ID_HEADER)
            _logger.info(
                "MCP dispatch method=%s request_id=%s session_id=%s protocol=%s "
                "user_agent=%s accept=%s remote=%s",
                method,
                jsonrequest.get("id", "notification"),
                session_id,
                request.httprequest.headers.get(MCP_PROTOCOL_VERSION_HEADER)
                or (jsonrequest.get("params") or {}).get("protocolVersion"),
                request.httprequest.user_agent.string,
                request.httprequest.headers.get("Accept"),
                request.httprequest.remote_addr,
            )
        except (ValueError, AttributeError):
            # Let parent handle JSON parsing errors properly
            session_id = request.httprequest.headers.get(MCP_SESSION_ID_HEADER)

        # Authentication is a transport-level policy and must run before protocol
        # or session errors can turn a missing credential into a JSON-RPC response.
        self._enforce_authentication(config, method)

        if method:
            self._validate_session_requirements(method, session_id, config)
        self._validate_protocol_version(config)

        return super().dispatch(endpoint, args)

    @staticmethod
    def _enforce_authentication(config, method_name):
        authentication_required = (
            config.authentication_policy == "protected"
            or method_name not in PUBLIC_MCP_METHODS
        )
        if authentication_required:
            request.env["ir.http"]._auth_method_mcp_bearer()

    def handle_error(self, exc: Exception):
        """
        Custom error handler that preserves MCP error codes and HTTP status codes
        """
        # Log all errors for debugging
        _logger.error(
            f"MCP Dispatcher handling error: {exc.__class__.__name__}: {exc}",
            exc_info=True,
        )

        # Handle MCP errors with custom HTTP status codes
        if isinstance(exc, MCPError) and exc.http_status != 200:
            # Build JSON-RPC error response with custom HTTP status
            response_data = {
                "jsonrpc": "2.0",
                "id": self.request_id,
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                },
            }
            return request.make_json_response(
                response_data,
                status=exc.http_status,
                headers={"Content-Type": "application/json"},
            )

        # Handle Werkzeug HTTP exceptions (401, 404, etc.)
        if isinstance(exc, werkzeug.exceptions.HTTPException):
            response_data = {
                "jsonrpc": "2.0",
                "id": self.request_id,
                "error": {
                    "code": exc.code,
                    "message": exc.description or str(exc),
                },
            }
            extra_headers = {"Content-Type": "application/json"}
            challenges = getattr(exc, "www_authenticate", None) or ()
            if challenges:
                extra_headers["WWW-Authenticate"] = str(challenges[0])
            return request.make_json_response(
                response_data,
                status=exc.code,
                headers=extra_headers,
            )

        # For everything else, let parent handle it
        return super().handle_error(exc)

    def pre_dispatch(self, rule, args):
        """
        Add custom MCP headers to CORS responses
        """
        # Let parent handle standard pre-dispatch (CORS, etc.)
        super().pre_dispatch(rule, args)

        # Add custom MCP headers to CORS responses
        routing = rule.endpoint.routing
        cors = routing.get("cors")
        if cors and self.request.httprequest.method == "OPTIONS":
            allowed_headers = (
                "Origin, X-Requested-With, Content-Type, Accept, Authorization, "
                "Mcp-Session-Id, Mcp-Protocol-Version"
            )
            self.request.future_response.headers.set(
                "Access-Control-Allow-Headers", allowed_headers
            )
            self.request.future_response.headers.set(
                "Access-Control-Expose-Headers",
                "Mcp-Session-Id, Mcp-Protocol-Version, X-MCP-Request-Id",
            )

    def _response(self, result=None, error=None):
        """
        Override to add MCP-specific headers to responses
        """
        # Use parent's _response for JSON-RPC structure
        response = super()._response(result, error)

        # Add MCP headers
        if hasattr(request, "mcp_session_id"):
            response.headers[MCP_SESSION_ID_HEADER] = request.mcp_session_id
        if hasattr(request, "mcp_request_id"):
            response.headers["X-MCP-Request-Id"] = request.mcp_request_id
        response.headers["Access-Control-Expose-Headers"] = (
            "Mcp-Session-Id, Mcp-Protocol-Version, X-MCP-Request-Id"
        )

        return response

    def _validate_session_requirements(
        self, method_name: str, session_id: str | None, config
    ):
        """
        Validate session requirements based on server mode and method
        Raises MCPError with appropriate HTTP status codes
        Following MCP SDK pattern (lines 677-704)
        """
        # Skip validation for test methods
        if method_name and method_name.startswith("test"):
            return

        # For stateless mode, no session validation needed
        if config.mode == "stateless":
            return

        # For stateful mode, check session requirements
        if method_name not in ["initialize", "ping", "notifications/initialized"]:
            if not session_id:
                raise MCPSessionError("Missing mcp-session-id header", http_status=400)

            session = (
                request.env["llm.mcp.session"]
                .sudo()
                .get_session(session_id, server_config=config)
            )
            if not session:
                raise MCPSessionError("Session not found", http_status=404)

            if session.user_id:
                current_user = request.env.user
                if not session.user_id.active or (
                    current_user
                    and not current_user._is_public()
                    and session.user_id != current_user
                ):
                    raise MCPSessionError(
                        "Session is no longer valid", http_status=404
                    )

            # Check if method is allowed in current session state
            if not session.is_method_allowed(method_name):
                raise MCPSessionError(
                    f"Method '{method_name}' not allowed in state '{session.state}'",
                    http_status=400,
                )

    def _validate_protocol_version(self, config):
        """
        Validate protocol version header in the request
        Following MCP SDK pattern (lines 706-726)
        """
        # Get protocol version from headers
        protocol_version = request.httprequest.headers.get(MCP_PROTOCOL_VERSION_HEADER)

        # If no version provided, that's OK (we'll use default)
        if not protocol_version:
            return

        if not config.is_protocol_version_supported(protocol_version):
            supported_versions = config.get_supported_versions_string()
            raise MCPProtocolError(
                f"Unsupported protocol version: {protocol_version}. "
                f"Supported versions: {supported_versions}",
                http_status=400,
            )
