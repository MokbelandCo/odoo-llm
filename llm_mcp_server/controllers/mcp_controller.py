"""
MCP Server Controller for Odoo

Ultra-thin HTTP controller that routes requests to appropriate Odoo models
following proper separation of concerns.
"""

from __future__ import annotations

import json
import logging
import time
from http import HTTPStatus

import werkzeug.exceptions
from mcp.types import InitializeResult
from pydantic import BaseModel

from odoo import http
from odoo.http import request

from ..mcp_json_dispatcher import MCPMethodNotFoundError

_logger = logging.getLogger(__name__)

# MCP SDK Constants
CONTENT_TYPE_JSON = "application/json"
MCP_SESSION_ID_HEADER = "Mcp-Session-Id"
MCP_PROTOCOL_VERSION_HEADER = "Mcp-Protocol-Version"


class MCPInitializeResponse(BaseModel):
    """Wrapper for MCP initialize method response"""

    result: InitializeResult
    session_id: str | None = None


class MCPController(http.Controller):
    """
    Ultra-thin MCP Server Controller following Odoo best practices.

    This controller delegates all business logic to Odoo models:
    - Config model handles initialize and server configuration
    - Tool model handles tools/list and tools/call
    """

    @http.route(
        ["/mcp", "/mcp/<string:server_name>"],
        type="mcp_json",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def mcp_endpoint(self, server_name=None, **params):
        """MCP endpoint for JSON-RPC methods using custom dispatcher"""
        started_at = time.monotonic()
        # Extract data from JSON-RPC request via dispatcher
        method = request.dispatcher.jsonrequest.get("method")
        request_id = request.dispatcher.request_id
        params = request.params or {}
        request.mcp_request_id = (
            str(request_id) if request_id is not None else "notification"
        )
        _logger.info(
            "MCP request started method=%s request_id=%s session_id=%s "
            "protocol=%s user_agent=%s accept=%s remote=%s",
            method,
            request.mcp_request_id,
            request.httprequest.headers.get(MCP_SESSION_ID_HEADER),
            request.httprequest.headers.get(MCP_PROTOCOL_VERSION_HEADER)
            or params.get("protocolVersion"),
            request.httprequest.user_agent.string,
            request.httprequest.headers.get("Accept"),
            request.httprequest.remote_addr,
        )

        # Check if method handler exists
        if not self._is_callable(method):
            raise MCPMethodNotFoundError(method)

        # Dispatch to appropriate handler
        dispatch_result = self._dispatch(method, params, request_id)

        # Handle special case for notifications that return HTTP Response directly
        if isinstance(dispatch_result, http.Response):
            return dispatch_result

        # Handle MCPInitializeResponse wrapper (from initialize method)
        if isinstance(dispatch_result, MCPInitializeResponse):
            result = dispatch_result.result
            session_id = dispatch_result.session_id
            # Store session_id for header response
            if session_id:
                request.mcp_session_id = session_id
        else:
            # All other methods return result directly
            result = dispatch_result

        _logger.info(
            "MCP request completed method=%s request_id=%s duration_ms=%.2f",
            method,
            request.mcp_request_id,
            (time.monotonic() - started_at) * 1000,
        )

        # Convert pydantic result object to dict. by_alias keeps the camelCase
        # keys the MCP wire format expects; MCP SDK 2.0 renamed the model fields
        # to snake_case and kept them as aliases.
        if hasattr(result, "model_dump"):
            return result.model_dump(exclude_none=True, by_alias=True)
        else:
            return result or {}

    @http.route(
        ["/mcp", "/mcp/<string:server_name>"],
        type="http",
        auth="mcp_bearer",
        methods=["DELETE"],
        csrf=False,
    )
    def mcp_delete_session(self, server_name=None):
        """MCP endpoint for session termination"""
        return self._handle_delete_session()

    def _handle_delete_session(self):
        """Handle DELETE request for session termination"""
        session_id = request.httprequest.headers.get("mcp-session-id")

        if not session_id:
            return http.Response(
                "Missing mcp-session-id header",
                status=HTTPStatus.BAD_REQUEST,  # Bad Request
            )

        # Find session using the model's get_session method
        config = self._get_request_config()
        session = request.env["llm.mcp.session"].get_session(
            session_id, server_config=config
        )

        if not session:
            return http.Response(
                "Session not found",
                status=HTTPStatus.NOT_FOUND,  # Not Found
            )

        session.terminate()
        return http.Response("", status=HTTPStatus.NO_CONTENT)  # No Content

    # MCP Method Handlers
    def _mcp_initialize(self, params, request_id):
        """Handle initialize method with protocol version validation"""
        config = self._get_request_config()

        # Extract protocol version from headers or params
        requested_version = request.httprequest.headers.get(
            MCP_PROTOCOL_VERSION_HEADER
        ) or params.get("protocolVersion")

        # Use default if no version requested
        negotiated_version = config.negotiate_protocol_version(requested_version)
        if requested_version and negotiated_version != requested_version:
            _logger.warning(
                "MCP client requested unsupported protocol %s; responding with %s",
                requested_version,
                negotiated_version,
            )

        # Get server response using the negotiated version
        result = config.handle_initialize_request(
            client_info=params.get("clientInfo"), protocol_version=negotiated_version
        )
        # For stateful mode, create new session
        if config.mode == "stateful":
            authenticated_user_id = (
                request.env.user.id
                if config.authentication_policy == "protected"
                and request.env.user
                and not request.env.user._is_public()
                else None
            )
            session = (
                request.env["llm.mcp.session"]
                .sudo()
                .create_new_session(
                    user_id=authenticated_user_id,
                    server_config=config,
                )
            )
            if authenticated_user_id:
                session._bind_request_identity()

            # Store client information in session
            if params.get("clientInfo"):
                session.client_info = params["clientInfo"]
            if params.get("capabilities"):
                session.client_capabilities = params["capabilities"]
            # Store the negotiated protocol version
            session.protocol_version = negotiated_version

            # Transition to initializing state
            session.transition_to("initializing")
            self._record_session_request(session, "initialize", request_id)

            # Return wrapped response with session_id
            return MCPInitializeResponse(result=result, session_id=session.session_id)

        # For stateless mode, return wrapped response without session_id
        return MCPInitializeResponse(result=result)

    def _mcp_notifications_initialized(self, params, request_id):
        """Handle notifications/initialized method"""
        # Get session ID from headers (validated by dispatcher)
        session_id = request.httprequest.headers.get("mcp-session-id")

        # Get session and transition to initialized state
        if session_id:
            config = self._get_request_config()
            session = (
                request.env["llm.mcp.session"]
                .sudo()
                .get_session(session_id, server_config=config)
            )

            if session and session.state == "initializing":
                self._record_session_request(
                    session, "notifications/initialized", request_id
                )
                session.transition_to("initialized")
                _logger.info(
                    "MCP session initialized session_id=%s protocol=%s client=%s",
                    session.session_id,
                    session.protocol_version,
                    session.client_info,
                )
                # Force immediate commit so concurrent requests see the updated state
                session.env.cr.commit()

        # For JSON-RPC notifications, use werkzeug.abort to bypass JSON-RPC entirely
        # Following Odoo's pattern from http.py line 2185 (and 2330 & 2333)
        werkzeug.exceptions.abort(
            http.Response(
                "",
                headers={"Content-Type": CONTENT_TYPE_JSON},
                status=HTTPStatus.ACCEPTED,
            )
        )

    def _mcp_ping(self, params, request_id):
        """Handle ping method"""
        self._record_current_session_request("ping", request_id)
        return {}

    def _mcp_tools_list(self, params, request_id):
        """Handle tools/list method"""
        session_id = request.httprequest.headers.get(MCP_SESSION_ID_HEADER)
        self._record_current_session_request("tools/list", request_id)
        config = self._get_request_config()
        if session_id and request.env.user and not request.env.user._is_public():
            session = (
                request.env["llm.mcp.session"]
                .sudo()
                .get_session(session_id, server_config=config)
            )
            if session:
                session._bind_request_identity()
        exec_ctx = config._get_mcp_execution_context()
        return (
            request.env["llm.tool"]
            .with_context(**exec_ctx)
            .get_mcp_tools_list(params=params)
        )

    def _mcp_tools_call(self, params, request_id):
        """Handle tools/call method"""
        # Get session ID from headers if available
        session_id = request.httprequest.headers.get(MCP_SESSION_ID_HEADER)
        self._record_current_session_request("tools/call", request_id)

        # Bind authenticated request identity if we have a session and authenticated user
        config = self._get_request_config()
        if session_id and request.env.user and not request.env.user._is_public():
            session = (
                request.env["llm.mcp.session"]
                .sudo()
                .get_session(session_id, server_config=config)
            )
            if session:
                session._bind_request_identity()

        exec_ctx = config._get_mcp_execution_context()
        return (
            request.env["llm.tool"]
            .with_context(**exec_ctx)
            .execute_mcp_tool(params=params)
        )

    def _record_current_session_request(self, method, request_id):
        session_id = request.httprequest.headers.get(MCP_SESSION_ID_HEADER)
        if not session_id:
            return
        config = self._get_request_config()
        session = (
            request.env["llm.mcp.session"]
            .sudo()
            .get_session(session_id, server_config=config)
        )
        if session:
            self._record_session_request(session, method, request_id)

    @staticmethod
    def _record_session_request(session, method, request_id):
        session.record_request(
            method,
            request_id=request_id,
            user_agent=request.httprequest.user_agent.string,
            accept=request.httprequest.headers.get("Accept"),
            remote_address=request.httprequest.remote_addr,
        )

    def _is_callable(self, method_name):
        """Check if method handler exists"""
        handler_name = f"_mcp_{method_name.replace('/', '_').replace('-', '_')}"
        return hasattr(self, handler_name) and callable(getattr(self, handler_name))

    def _dispatch(self, method_name, params, request_id):
        """Dispatch MCP method to appropriate handler"""
        # Transform method name to handler name
        handler_name = f"_mcp_{method_name.replace('/', '_').replace('-', '_')}"

        # Get handler method
        handler = getattr(self, handler_name, None)
        if not handler:
            raise MCPMethodNotFoundError(method_name)

        # Call handler
        return handler(params, request_id)

    @http.route(
        ["/mcp/health", "/mcp/<string:server_name>/health"],
        type="http",
        auth="public",
        methods=["GET", "POST"],
    )
    def health_check(self, server_name=None):
        """Health check endpoint"""
        config = self._get_request_config(strip_suffix="/health")
        health_data = config.get_health_status_data()

        return http.Response(
            json.dumps(health_data, indent=2),
            headers={"Content-Type": CONTENT_TYPE_JSON},
            status=HTTPStatus.OK,
        )

    @staticmethod
    def _get_request_config(strip_suffix=None):
        path = request.httprequest.path.rstrip("/")
        if strip_suffix and path.endswith(strip_suffix):
            path = path[: -len(strip_suffix)]
        return request.env["llm.mcp.server.config"].sudo().get_config_for_request(path)
