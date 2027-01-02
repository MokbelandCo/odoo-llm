import copy
import json
import logging

from odoo import api, models
from odoo.exceptions import UserError

from ..tool_result import (
    ToolResultError,
    normalize_tool_result,
    tool_error_text,
    type_name,
)

_logger = logging.getLogger(__name__)


class MailMessage(models.Model):
    """Extension of mail.message to handle tool operations."""

    _inherit = "mail.message"

    @api.model
    def _get_thread_tools(self, thread_model):
        """Tools the thread may call right now, as sent to the provider."""
        if hasattr(thread_model, "_get_effective_tools"):
            return thread_model._get_effective_tools()
        return thread_model.tool_ids.filtered("active")

    def get_tool_calls(self):
        """Get tool calls from assistant message body_json."""
        self.ensure_one()
        if self.llm_role != "assistant" or not self.body_json:
            return []
        return self.body_json.get("tool_calls", [])

    def has_tool_calls(self):
        """Check if assistant message has tool calls."""
        self.ensure_one()
        return bool(self.get_tool_calls())

    def post_tool_call(self, tool_call, thread_model=None):
        """Create a tool message from tool call data.

        Args:
            tool_call (dict): Tool call data from LLM response
            thread_model (recordset): The thread model that owns this message

        Returns:
            mail.message: The created tool message
        """
        if not self._validate_tool_call(tool_call):
            raise UserError(f"Invalid tool call: {tool_call}")

        function = tool_call.get("function", {})
        tool_name = function.get("name", "unknown_tool")

        # Validate tool exists in thread if thread model is provided
        if thread_model and hasattr(thread_model, "tool_ids"):
            tools = self._get_thread_tools(thread_model)
            if not tools.filtered(lambda t: t.name == tool_name):
                raise UserError(f"Tool '{tool_name}' not found in thread")

        # Validate and parse arguments
        arguments = self._parse_tool_arguments(function.get("arguments", "{}"))

        tool_data = {
            "type": "tool_execution",
            "tool_call_id": tool_call["id"],
            "tool_call": tool_call,
            "status": "requested",
            "tool_name": tool_name,
            "arguments": arguments,
        }

        _logger.debug(f"Creating tool message for {tool_name} with args: {arguments}")

        # Create the message on the thread model if provided, otherwise on self
        if thread_model:
            return thread_model.message_post(
                body=f"Executing {tool_name}",
                body_json=tool_data,
                llm_role="tool",
                author_id=False,
            )
        else:
            # If called on a message record, use its model and res_id
            return self.env["mail.message"].create(
                {
                    "model": self.model,
                    "res_id": self.res_id,
                    "body_json": tool_data,
                    "subtype_xmlid": "llm.mt_tool",
                    "author_id": False,
                    "body": f"Executing {tool_name}",
                }
            )

    def execute_tool_call(self, thread_model=None):
        """Execute a tool call for this message and update it with the result.

        Args:
            thread_model (recordset): The thread model that owns this message

        Yields:
            dict: Status updates for streaming

        Returns:
            mail.message: The updated tool message
        """
        self.ensure_one()

        if self.llm_role != "tool":
            raise UserError("Can only execute tool calls on tool messages")

        tool_data = self.get_tool_data()
        if not tool_data:
            _logger.error(f"No tool data found in message {self.id}")
            raise UserError("Invalid tool message format")

        if tool_data.get("status") != "requested":
            _logger.warning(
                f"Tool message {self.id} status is not 'requested': {tool_data.get('status')}"
            )
            return self

        tool_call_def = tool_data.get("tool_call")
        if not tool_call_def:
            raise UserError("No tool call definition found in message")

        fn = tool_call_def.get("function", {})
        name = fn.get("name", "unknown_tool")
        args = fn.get("arguments")

        # Emit tool_called event
        yield {
            "type": "tool_called",
            "tool_data": {
                "tool_call_id": tool_data.get("tool_call_id"),
                "tool_name": name,
                "arguments": self._parse_tool_arguments(args) if args else {},
                "status": "executing",
            },
        }

        # Keys left by an earlier attempt do not describe this one.
        for key in ("result", "error", "execution_state"):
            tool_data.pop(key, None)
        tool_data["status"] = "executing"
        # A failure is stored from this copy, which never holds the result.
        failure_data = copy.deepcopy(tool_data)
        self.write({"body_json": tool_data})
        yield {"type": "message_update", "message": self.to_store_format()}

        ran = False
        storing = False
        try:
            with self.env.cr.savepoint():
                result = self._execute_tool_with_context(name, args, thread_model)
                if result is None:
                    raise UserError(f"No result returned from tool '{name}'")
                ran = True
                self.env.flush_all()
                storing = True

                tool_data["status"] = "completed"
                tool_data["result"] = result
                tool_data = normalize_tool_result(
                    self._postprocess_tool_data(tool_data, thread_model)
                )
                self.write({"body_json": tool_data})
                # PostgreSQL checks the JSON here, before success is announced.
                self.env.flush_all()

                # Emit tool_succeeded event
                yield {
                    "type": "tool_succeeded",
                    "tool_data": {
                        "tool_call_id": tool_data.get("tool_call_id"),
                        "tool_name": name,
                        "arguments": self._parse_tool_arguments(args) if args else {},
                        "status": "completed",
                        "result": tool_data.get("result"),
                    },
                }

        except Exception as e:
            if storing and not isinstance(e, ToolResultError):
                # The text of this error can quote the result.
                error = f"The tool result could not be stored ({type_name(e)})."
            else:
                error = tool_error_text(e)
            if (ran or isinstance(e, ToolResultError)) and not self._is_read_only_tool(
                name, thread_model
            ):
                failure_data["execution_state"] = "unknown_execution"
                error = f"{error} {self.env['llm.tool']._unknown_outcome_text()}"
            _logger.error("Error executing tool %s: %s", name, error)
            failure_data.update(status="error", error=error)
            self.write({"body_json": failure_data})

            # Emit tool_failed event
            yield {
                "type": "tool_failed",
                "tool_data": {
                    "tool_call_id": failure_data.get("tool_call_id"),
                    "tool_name": name,
                    "arguments": self._parse_tool_arguments(args) if args else {},
                    "status": "error",
                    "error": error,
                },
            }

        yield {"type": "message_update", "message": self.to_store_format()}
        return self

    def _is_read_only_tool(self, tool_name, thread_model=None):
        if not thread_model and self.model and self.res_id:
            thread_model = self.env[self.model].browse(self.res_id)
        if not thread_model or not hasattr(thread_model, "tool_ids"):
            return False
        tool = self._get_thread_tools(thread_model).filtered(
            lambda t: t.name == tool_name
        )[:1]
        return bool(tool.read_only_hint)

    def _postprocess_tool_data(self, tool_data, thread_model=None):
        """Hook to enrich a completed tool message before it is stored.

        Called inside the tool savepoint with ``tool_data["result"]`` set.
        Chat modules override it to register record references
        (``llm_tool.record_reference``) found in the result.

        Returns:
            dict: the tool data to persist in ``body_json``. It is checked as
            JSON data again, and a failure here rolls the tool back.
        """
        return tool_data

    def _validate_tool_call(self, tool_call):
        """Validate tool call structure.

        Args:
            tool_call (dict): Tool call data to validate

        Returns:
            bool: True if valid, False otherwise
        """
        if not isinstance(tool_call, dict):
            _logger.error(f"Tool call is not a dict: {tool_call}")
            return False

        if not tool_call.get("id"):
            _logger.error(f"Tool call missing ID: {tool_call}")
            return False

        function = tool_call.get("function", {})
        if not function.get("name"):
            _logger.error(f"Tool call missing function name: {tool_call}")
            return False

        return True

    def _parse_tool_arguments(self, arguments_str):
        """Parse and validate tool arguments.

        Args:
            arguments_str (str or dict): Tool arguments to parse

        Returns:
            dict: Parsed arguments
        """
        try:
            if isinstance(arguments_str, str):
                return json.loads(arguments_str)
            elif isinstance(arguments_str, dict):
                return arguments_str
            else:
                _logger.warning(f"Unexpected arguments type: {type(arguments_str)}")
                return {}
        except json.JSONDecodeError as e:
            _logger.error(f"Invalid JSON in tool arguments: {arguments_str}")
            raise UserError(f"Invalid tool arguments format: {e}") from e

    def _execute_tool_with_context(self, tool_name, arguments_str, thread_model=None):
        """Execute a tool with proper context.

        Args:
            tool_name (str): Name of the tool to execute
            arguments_str (str): Tool arguments as JSON string
            thread_model (recordset): The thread model that owns this message

        Returns:
            Any: Tool execution result
        """
        if not thread_model:
            # Try to get thread model from message context
            if self.model and self.res_id:
                thread_model = self.env[self.model].browse(self.res_id)
            else:
                raise UserError("No thread model available for tool execution")

        # Find the tool in the thread
        if not hasattr(thread_model, "tool_ids"):
            raise UserError(f"Thread model {thread_model._name} does not support tools")

        tool = self._get_thread_tools(thread_model).filtered(
            lambda t: t.name == tool_name
        )[:1]
        if not tool:
            raise UserError(f"Tool '{tool_name}' not found in thread")

        # Parse arguments
        arguments = (
            json.loads(arguments_str)
            if isinstance(arguments_str, str)
            else arguments_str
        )

        # Same company context a normal RPC sends: the browser switcher list,
        # main company first. Absent on MCP and other non-browser runs.
        company_ids = self.env.context.get("allowed_company_ids")
        tool_context = {"message": self}
        if company_ids:
            tool_context["allowed_company_ids"] = list(company_ids)
        return tool.with_context(**tool_context).execute(arguments)

    def create_tool_error_message(self, tool_call, error_msg, thread_model=None):
        """Create an error tool message.

        Args:
            tool_call (dict): Tool call data
            error_msg (str): Error message
            thread_model (recordset): The thread model that owns this message

        Returns:
            mail.message: The created error message
        """
        tool_data = {
            "type": "tool_execution",
            "tool_call_id": tool_call.get("id", "unknown"),
            "tool_call": tool_call,
            "status": "error",
            "error": error_msg,
            "tool_name": tool_call.get("function", {}).get("name", "unknown_tool"),
        }

        if thread_model:
            return thread_model.message_post(
                body_json=tool_data, llm_role="tool", author_id=False
            )
        else:
            return self.env["mail.message"].create(
                {
                    "model": self.model,
                    "res_id": self.res_id,
                    "body_json": tool_data,
                    "subtype_xmlid": "llm.mt_tool",
                    "author_id": False,
                }
            )

    def get_tool_data(self):
        """Get tool data from body_json if this is a tool message.

        Returns:
            dict or None: Tool data if this is a tool message, None otherwise
        """
        self.ensure_one()
        if self.llm_role == "tool" and self.body_json:
            return self.body_json
        return None

    def is_tool_message_with_status(self, status):
        """Check if this is a tool message with a specific status.

        Args:
            status (str): Status to check for ('requested', 'executing', 'completed', 'error')

        Returns:
            bool: True if this is a tool message with the specified status
        """
        self.ensure_one()
        tool_data = self.get_tool_data()
        if not tool_data:
            return False
        return tool_data.get("status") == status
