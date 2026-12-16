import io
import json
import logging
import math
import os
import re
import uuid
from urllib.parse import urlparse

from openai import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    OpenAI,
    RateLimitError,
)

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.llm.models.llm_transcription import (
    LLMTranscriptionError,
    close_live_session,
    create_live_session,
    get_live_session,
)
from odoo.addons.llm.utils.embedding_limits import (
    LLMEmbeddingError,
    classify_embedding_exception,
)

from ..utils.openai_capabilities import (
    CHAT_COMPLETIONS,
    ENDPOINT_PATHS,
    ENDPOINTS,
    KIND_AUDIO_CHAT,
    KIND_COMPLETION,
    KIND_EMBEDDING,
    KIND_IMAGE,
    KIND_LABELS,
    KIND_MODERATION,
    KIND_REALTIME,
    KIND_SEARCH,
    KIND_SPEECH,
    KIND_TRANSCRIPTION,
    RESPONSES,
    SAMPLING_PARAMS,
    VERBOSITY_VALUES,
    lookup,
)
from ..utils.openai_message_validator import OpenAIMessageValidator
from ..utils.openai_responses import (
    OpenAIChatError,
    chat_tool_choice_to_responses,
    chat_tool_to_responses,
    messages_to_input,
    normalize_response,
    redact,
    response_chunks,
    stream_chunks,
    strip_replay_state,
)

_logger = logging.getLogger(__name__)

OPENAI_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

OPENAI_TO_ODOO_STATE_MAPPING = {
    "validating_files": "validating",
    "preparing": "preparing",
    "queued": "queued",
    "running": "training",
    "succeeded": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
}


class LLMProvider(models.Model):
    _inherit = "llm.provider"

    @api.model
    def _get_available_services(self):
        services = super()._get_available_services()
        return services + [("openai", "OpenAI")]

    def openai_get_client(self):
        """Get OpenAI client instance"""
        return OpenAI(api_key=self.api_key, base_url=self.api_base or None)

    def openai_normalize_prepend_messages(self, prepend_messages):
        """Normalize prepend_messages for OpenAI format.

        OpenAI accepts both string and list content formats,
        so no transformation needed.

        Args:
            prepend_messages: List of message dicts to normalize

        Returns:
            List of message dicts (unchanged)
        """
        return prepend_messages or []

    # OpenAI specific implementation
    def openai_format_tools(self, tools):
        """Format tools for OpenAI"""
        return [self._openai_format_tool(tool) for tool in tools]

    def _openai_format_tool(self, tool):
        """Convert a tool to OpenAI format

        Args:
            tool: llm.tool record to convert

        Returns:
            Dictionary in OpenAI tool format
        """
        try:
            if tool.input_schema:
                try:
                    schema = json.loads(tool.input_schema)
                    return self._create_openai_tool_from_schema(schema, tool)
                except json.JSONDecodeError:
                    _logger.error(f"Invalid JSON schema for tool {tool.name}")

            schema = tool.get_input_schema()
            if schema:
                return self._create_openai_tool_from_schema(schema, tool)

            _logger.warning(
                f"Could not get schema for tool {tool.name}, using fallback",
            )
            schema = {"type": "object", "properties": {}, "required": []}
            return self._create_openai_tool_from_schema(schema, tool)

        except Exception as e:
            _logger.error(f"Error formatting tool {tool.name}: {e!s}", exc_info=True)
            schema = {
                "title": tool.name,
                "description": tool.description,
                "properties": {},
                "required": [],
            }
            return self._create_openai_tool_from_schema(schema, tool)

    def _recursively_patch_schema_items(self, schema_node):
        """Recursively ensure 'items' dictionaries have a 'type' defined."""
        if not isinstance(schema_node, dict):
            return

        if "items" in schema_node and isinstance(schema_node["items"], dict):
            items_dict = schema_node["items"]
            if "type" not in items_dict:
                items_dict["type"] = "string"
            self._recursively_patch_schema_items(items_dict)

        if "properties" in schema_node and isinstance(schema_node["properties"], dict):
            for prop_schema in schema_node["properties"].values():
                self._recursively_patch_schema_items(prop_schema)

        for combiner in ["anyOf", "allOf", "oneOf"]:
            if combiner in schema_node and isinstance(schema_node[combiner], list):
                for sub_schema in schema_node[combiner]:
                    self._recursively_patch_schema_items(sub_schema)

    def _create_openai_tool_from_schema(self, schema, tool):
        """Convert a JSON schema dictionary to an OpenAI tool format,
        patching missing item types recursively.
        Args:
            schema: JSON schema dictionary
            tool: llm.tool record

        Returns:
            Dictionary in OpenAI tool format
        """
        if not schema:
            _logger.warning(
                f"Could not generate schema for tool {tool.name}, skipping.",
            )
            return None

        # Ensure all nested 'items' have a 'type' for broader compatibility
        parameters_schema = schema  # Modify the schema directly before formatting
        self._recursively_patch_schema_items(parameters_schema)

        # Format according to OpenAI requirements
        formatted_tool = {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": {
                    "type": "object",
                    "properties": parameters_schema.get("properties", {}),
                    "required": parameters_schema.get("required", []),
                },
            },
        }

        return formatted_tool

    def openai_chat(
        self,
        messages,
        model=None,
        stream=False,
        tools=None,
        prepend_messages=None,
        **kwargs,
    ):
        """Send chat messages using OpenAI with tools support.

        Args:
            messages: mail.message recordset to send
            model: Optional specific model to use
            stream: Whether to stream the response
            tools: llm.tool recordset of available tools
            prepend_messages: List of pre-formatted message dicts to prepend
            **kwargs: Additional OpenAI-specific parameters (``tool_choice``,
                ``openai_endpoint``, ``reasoning_effort``, ``max_output_tokens``
                / ``max_tokens``, ``verbosity``, ``temperature``, ``top_p``,
                ``parallel_tool_calls``). Unsupported ones are omitted per
                model; invalid values raise :class:`OpenAIChatError`.

        Returns:
            Generator yielding response chunks if streaming, else complete response
        """
        model = self.get_model(model, "chat")

        formatted_messages = self.format_messages(messages, model=model)

        # Prepend messages (system prompts, etc.) if provided
        if prepend_messages:
            formatted_messages = prepend_messages + formatted_messages

        if not self._openai_uses_capability_routing():
            return self._openai_chat_legacy(
                model, formatted_messages, stream, tools, kwargs
            )

        capabilities = model._openai_capabilities()
        options = self._openai_chat_options(model, kwargs)
        formatted_tools = self._openai_formatted_tools(tools, model)
        endpoint = self._openai_select_endpoint(
            capabilities,
            options.pop("endpoint"),
            bool(formatted_tools),
            options.get("reasoning_effort"),
        )
        if endpoint == RESPONSES:
            return self._openai_responses_chat(
                model, capabilities, formatted_messages, stream,
                formatted_tools, options, kwargs,
            )
        return self._openai_completions_chat(
            model, capabilities, formatted_messages, stream,
            formatted_tools, options, kwargs,
        )

    def _openai_chat_legacy(self, model, formatted_messages, stream, tools, kwargs):
        """Chat Completions as before mh-1312, for OpenAI-compatible hosts.

        Mistral and self-hosted ``api_base`` servers speak Chat Completions
        but do not follow OpenAI's per-model contract, so nothing is filtered.
        """
        params = {
            "model": model.name,
            "stream": stream,
            "messages": strip_replay_state(formatted_messages),
        }
        if tools:
            formatted_tools = self.format_tools(tools)
            if formatted_tools:
                params["tools"] = formatted_tools
                params["tool_choice"] = kwargs.get("tool_choice", "auto")

        response = self.client.chat.completions.create(**params)

        if not stream:
            return self._openai_process_non_streaming_response(response)
        return self._openai_process_streaming_response(response)

    # ------------------------------------------------------------------
    # Capability routing (official OpenAI API)
    # ------------------------------------------------------------------
    def _openai_uses_capability_routing(self):
        """Per-model routing applies to OpenAI's own API only."""
        if self.service != "openai":
            return False
        if not self.api_base:
            return True
        host = (urlparse(self.api_base).hostname or "").lower()
        return host == "api.openai.com" or host.endswith(".api.openai.com")

    def _openai_chat_options(self, model, kwargs):
        """Model-level settings, overridden by explicit call arguments."""
        options = {
            "endpoint": model.openai_endpoint or "auto",
            "reasoning_effort": model.openai_reasoning_effort or None,
            "max_output_tokens": model.openai_max_output_tokens or None,
            "verbosity": model.openai_verbosity or None,
        }
        aliases = {
            "openai_endpoint": "endpoint",
            "reasoning_effort": "reasoning_effort",
            "max_output_tokens": "max_output_tokens",
            "max_completion_tokens": "max_output_tokens",
            "max_tokens": "max_output_tokens",
            "verbosity": "verbosity",
            "parallel_tool_calls": "parallel_tool_calls",
        }
        for key, target in aliases.items():
            if kwargs.get(key) is not None:
                options[target] = kwargs[key]
        for key in SAMPLING_PARAMS:
            if kwargs.get(key) is not None:
                options[key] = kwargs[key]
        return options

    def _openai_formatted_tools(self, tools, model):
        """Format and validate tools. A tool that cannot be sent is an error."""
        if not tools:
            return []
        formatted = self.format_tools(tools)
        result = []
        for tool, spec in zip(tools, formatted):
            name = ((spec or {}).get("function") or {}).get("name")
            if not spec or not name:
                raise OpenAIChatError(
                    _("Tool '%(tool)s' has no usable schema and cannot be sent to %(model)s.")
                    % {"tool": tool.name, "model": model.name},
                    model=model.name, param="tools", code="invalid_tool",
                )
            if not OPENAI_TOOL_NAME_RE.match(name):
                raise OpenAIChatError(
                    _(
                        "Tool name '%(tool)s' is not accepted by OpenAI: use 1 to 64 "
                        "letters, digits, underscores or hyphens."
                    )
                    % {"tool": name},
                    model=model.name, param="tools.name", code="invalid_tool_name",
                )
            parameters = spec["function"].get("parameters") or {}
            if parameters.get("type") != "object":
                raise OpenAIChatError(
                    _("Tool '%(tool)s' parameters must be a JSON object schema.")
                    % {"tool": name},
                    model=model.name, param="tools.parameters", code="invalid_tool_schema",
                )
            result.append(spec)
        return result

    def _openai_select_endpoint(self, capabilities, requested, has_tools, effort):
        """Pick the endpoint, or explain why the combination cannot work.

        ``auto`` keeps Chat Completions for non-reasoning models (the GPT-4
        class, unchanged behavior) and uses Responses for reasoning models,
        Responses-only models and any request whose tools need it. Tools are
        never dropped to make a request fit.
        """
        model = capabilities.model_id
        if not capabilities.chat_capable:
            kind = KIND_LABELS.get(capabilities.kind, capabilities.kind)
            raise OpenAIChatError(
                _(
                    "OpenAI model %(model)s is a %(kind)s model and cannot be used for "
                    "chat. Choose a chat model, or run 'Probe OpenAI Capabilities' on "
                    "the model if it is new."
                )
                % {"model": model, "kind": kind},
                model=model, param="model", code="unsupported_model",
            )
        if not capabilities.verified:
            raise OpenAIChatError(
                _(
                    "OpenAI model %(model)s is not in the verified capability list. "
                    "Run 'Probe OpenAI Capabilities' on the model before using it for chat."
                )
                % {"model": model},
                model=model, param="model", code="unverified_model",
            )
        requested = requested or "auto"
        if requested in ENDPOINTS:
            if not capabilities.supports_endpoint(requested):
                raise OpenAIChatError(
                    _("OpenAI model %(model)s does not support %(endpoint)s. Supported: %(supported)s.")
                    % {
                        "model": model,
                        "endpoint": ENDPOINT_PATHS[requested],
                        "supported": ", ".join(ENDPOINT_PATHS[e] for e in capabilities.endpoints),
                    },
                    model=model, endpoint=requested, param="endpoint", code="unsupported_endpoint",
                )
            if has_tools and not capabilities.tools_supported(requested, effort):
                raise OpenAIChatError(
                    self._openai_tools_unsupported_message(capabilities, requested, effort),
                    model=model, endpoint=requested, param="tools", code="unsupported_tools",
                )
            return requested
        if requested != "auto":
            raise OpenAIChatError(
                _("Unknown OpenAI endpoint setting '%s'.") % requested,
                model=model, param="endpoint", code="invalid_endpoint",
            )
        prefer_completions = (
            not capabilities.reasoning and capabilities.supports_endpoint(CHAT_COMPLETIONS)
        )
        order = (CHAT_COMPLETIONS, RESPONSES) if prefer_completions else (RESPONSES, CHAT_COMPLETIONS)
        for endpoint in order:
            if not capabilities.supports_endpoint(endpoint):
                continue
            if has_tools and not capabilities.tools_supported(endpoint, effort):
                continue
            return endpoint
        raise OpenAIChatError(
            self._openai_tools_unsupported_message(capabilities, None, effort),
            model=model, param="tools", code="unsupported_tools",
        )

    def _openai_tools_unsupported_message(self, capabilities, endpoint, effort):
        model = capabilities.model_id
        if (
            endpoint == CHAT_COMPLETIONS
            and capabilities.cc_function_tools == "effort_none"
        ):
            return _(
                "OpenAI model %(model)s only accepts function tools on "
                "/v1/chat/completions with reasoning effort 'none' (current: %(effort)s). "
                "Use the Responses endpoint or set reasoning effort to 'none'."
            ) % {"model": model, "effort": capabilities.effective_effort(endpoint, effort)}
        if endpoint:
            return _(
                "OpenAI model %(model)s does not accept function tools on %(endpoint)s. "
                "Use the Responses endpoint (automatic routing) or remove the tools."
            ) % {"model": model, "endpoint": ENDPOINT_PATHS[endpoint]}
        return _(
            "OpenAI model %(model)s does not support function tools on any endpoint. "
            "Choose another model or remove the tools from this assistant."
        ) % {"model": model}

    def _openai_build_options(self, capabilities, endpoint, options):
        """Endpoint-specific request parameters for this model.

        Parameters the model does not accept at all are omitted (and named
        in the log); a value the model rejects raises an actionable error.
        """
        model = capabilities.model_id
        params = {}
        omitted = []
        effort = options.get("reasoning_effort")
        if effort:
            if not capabilities.reasoning:
                omitted.append("reasoning_effort")
                effort = None
            else:
                allowed = capabilities.efforts_for(endpoint)
                if allowed and effort not in allowed:
                    raise OpenAIChatError(
                        _(
                            "OpenAI model %(model)s does not accept reasoning effort "
                            "'%(effort)s' on %(endpoint)s. Supported: %(allowed)s."
                        )
                        % {
                            "model": model,
                            "effort": effort,
                            "endpoint": ENDPOINT_PATHS[endpoint],
                            "allowed": ", ".join(allowed),
                        },
                        model=model, endpoint=endpoint, param="reasoning_effort",
                        code="unsupported_value",
                    )
                if endpoint == RESPONSES:
                    params["reasoning"] = {"effort": effort}
                else:
                    params["reasoning_effort"] = effort
        max_tokens = options.get("max_output_tokens")
        if max_tokens:
            key = "max_output_tokens" if endpoint == RESPONSES else "max_completion_tokens"
            params[key] = int(max_tokens)
        verbosity = options.get("verbosity")
        if verbosity:
            if verbosity not in VERBOSITY_VALUES:
                raise OpenAIChatError(
                    _("Verbosity must be one of %s.") % ", ".join(VERBOSITY_VALUES),
                    model=model, endpoint=endpoint, param="verbosity", code="invalid_value",
                )
            if not capabilities.verbosity:
                omitted.append("verbosity")
            elif endpoint == RESPONSES:
                params["text"] = {"verbosity": verbosity}
            else:
                params["verbosity"] = verbosity
        sampling_ok = capabilities.sampling_allowed(endpoint, effort)
        for key in SAMPLING_PARAMS:
            if options.get(key) is None:
                continue
            if not sampling_ok or (endpoint == RESPONSES and key == "logprobs"):
                omitted.append(key)
            else:
                params[key] = options[key]
        if omitted:
            _logger.info(
                "OpenAI chat: omitted %s, not supported by model %s on %s",
                ", ".join(omitted), model, ENDPOINT_PATHS[endpoint],
            )
        return params

    def _openai_responses_chat(self, model, capabilities, formatted_messages, stream,
                               formatted_tools, options, kwargs):
        params = {
            "model": model.name,
            "input": messages_to_input(formatted_messages, model.name),
            "store": False,
        }
        if capabilities.reasoning:
            params["include"] = ["reasoning.encrypted_content"]
        params.update(self._openai_build_options(capabilities, RESPONSES, options))
        if formatted_tools:
            params["tools"] = [chat_tool_to_responses(tool) for tool in formatted_tools]
            params["tool_choice"] = chat_tool_choice_to_responses(
                kwargs.get("tool_choice") or "auto"
            )
            if options.get("parallel_tool_calls") is not None:
                params["parallel_tool_calls"] = bool(options["parallel_tool_calls"])

        if stream and capabilities.streaming:
            events = self._openai_api_call(
                RESPONSES, model.name,
                lambda: self.client.responses.create(stream=True, **params),
            )
            return self._openai_guard_stream(
                stream_chunks(events, model.name), RESPONSES, model.name
            )
        response = self._openai_api_call(
            RESPONSES, model.name, lambda: self.client.responses.create(**params)
        )
        result = normalize_response(response, model.name)
        if stream:
            # Models without streaming still feed a streaming caller.
            return response_chunks(result)
        return result

    def _openai_completions_chat(self, model, capabilities, formatted_messages, stream,
                                 formatted_tools, options, kwargs):
        params = {
            "model": model.name,
            "messages": strip_replay_state(formatted_messages),
        }
        params.update(self._openai_build_options(capabilities, CHAT_COMPLETIONS, options))
        if formatted_tools:
            params["tools"] = formatted_tools
            params["tool_choice"] = kwargs.get("tool_choice") or "auto"
            if options.get("parallel_tool_calls") is not None:
                params["parallel_tool_calls"] = bool(options["parallel_tool_calls"])
        use_stream = stream and capabilities.streaming
        response = self._openai_api_call(
            CHAT_COMPLETIONS, model.name,
            lambda: self.client.chat.completions.create(stream=use_stream, **params),
        )
        if use_stream:
            return self._openai_guard_stream(
                self._openai_process_streaming_response(
                    response, require_finish=True, model_name=model.name
                ),
                CHAT_COMPLETIONS, model.name,
            )
        result = self._openai_process_non_streaming_response(
            response, model_name=model.name, strict=True
        )
        if stream:
            return response_chunks(result)
        return result

    def _openai_api_call(self, endpoint, model_name, call):
        try:
            return call()
        except OpenAIChatError:
            raise
        except APIError as error:
            raise self._openai_chat_error(error, endpoint, model_name) from None

    def _openai_guard_stream(self, chunks, endpoint, model_name):
        """Map SDK errors raised while iterating a stream to OpenAIChatError."""
        try:
            yield from chunks
        except OpenAIChatError as error:
            _logger.warning("OpenAI chat stream failed: %s", error.log_details())
            raise
        except APIError as error:
            raise self._openai_chat_error(error, endpoint, model_name) from None

    def _openai_chat_error(self, error, endpoint, model_name):
        """Actionable chat error: model, endpoint, parameter, provider code.

        Only structured error fields are kept; request/response bodies and
        the API key never reach the message or the log.
        """
        status = getattr(error, "status_code", None)
        body = getattr(error, "body", None)
        detail = body.get("error", body) if isinstance(body, dict) else {}
        if not isinstance(detail, dict):
            detail = {}
        code = detail.get("code") or getattr(error, "code", None)
        param = detail.get("param") or getattr(error, "param", None)
        provider_message = redact(detail.get("message") or "")
        retryable = isinstance(error, (APIConnectionError, RateLimitError)) or (
            status is not None and status >= 500
        )
        if isinstance(error, AuthenticationError) or status in (401, 403):
            summary = _("OpenAI rejected the API key or its permissions.")
            provider_message = ""
        elif isinstance(error, RateLimitError) or status == 429:
            summary = _("OpenAI is rate limiting requests; try again shortly.")
        elif isinstance(error, (APIConnectionError, APITimeoutError)):
            summary = _("OpenAI could not be reached; try again.")
        elif status == 404:
            summary = _("This OpenAI account cannot use the model.")
        else:
            summary = _("OpenAI rejected the request.")
        message = _("%(summary)s Model: %(model)s, endpoint: %(endpoint)s") % {
            "summary": summary,
            "model": model_name,
            "endpoint": ENDPOINT_PATHS[endpoint],
        }
        if param:
            message += _(", parameter: %s") % param
        if code:
            message += _(", code: %s") % code
        message += "."
        if provider_message:
            message += " " + provider_message
        chat_error = OpenAIChatError(
            message, model=model_name, endpoint=endpoint, param=param, code=code,
            status=status, retryable=retryable,
        )
        _logger.warning("OpenAI chat request failed: %s", chat_error.log_details())
        return chat_error

    # ------------------------------------------------------------------
    # Capability probe
    # ------------------------------------------------------------------
    OPENAI_PROBE_TOOL = {
        "type": "function",
        "function": {
            "name": "odoo_capability_probe",
            "description": "Record that tool calling works. Always call it.",
            "parameters": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
            },
        },
    }
    #: 8x8 white PNG used to check image input.
    OPENAI_PROBE_IMAGE = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAD0lEQVR4"
        "nGP4jwMwDC0JALoev0Ewkwr8AAAAAElFTkSuQmCC"
    )

    def openai_probe_model(self, model):
        """Send minimal requests to learn which endpoints/tools/images a model accepts.

        Each check is a tiny request (a few output tokens). Only structured
        error fields are recorded, never response bodies.
        """
        self.ensure_one()
        if not self._openai_uses_capability_routing():
            raise UserError(_("Capability probing is only available for the OpenAI API."))
        name = model.name
        user_text = [{"role": "user", "content": "Reply with the single word OK."}]
        user_image = [{
            "role": "user",
            "content": [
                {"type": "text", "text": "Reply with the single word OK."},
                {"type": "image_url", "image_url": {"url": self.OPENAI_PROBE_IMAGE}},
            ],
        }]
        tool_prompt = [{"role": "user", "content": "Call the odoo_capability_probe tool."}]
        result = {
            "checked_at": fields.Datetime.to_string(fields.Datetime.now()),
            "endpoints": {},
            "errors": {},
        }

        def attempt(label, call):
            try:
                return call()
            except Exception as error:  # noqa: BLE001 - every outcome is recorded
                status = getattr(error, "status_code", None)
                body = getattr(error, "body", None)
                detail = body.get("error", body) if isinstance(body, dict) else {}
                detail = detail if isinstance(detail, dict) else {}
                result["errors"][label] = {
                    "status": status,
                    "code": detail.get("code"),
                    "param": detail.get("param"),
                    "type": type(error).__name__,
                }
                return None

        def responses(messages, **extra):
            return self.client.responses.create(
                model=name, input=messages_to_input(messages, name), store=False,
                max_output_tokens=256, **extra,
            )

        def completions(messages, **extra):
            return self.client.chat.completions.create(
                model=name, messages=messages, max_completion_tokens=256, **extra,
            )

        reasoning = False
        text = attempt("responses.text", lambda: responses(user_text))
        r_result = {"text": text is not None}
        if text is not None:
            # Non-reasoning models reject the reasoning parameter outright;
            # token usage on a trivial prompt is not a reliable signal.
            reasoning = attempt(
                "responses.reasoning",
                lambda: responses(user_text, reasoning={"effort": "medium"}),
            ) is not None
            tool = attempt("responses.tools", lambda: responses(
                tool_prompt,
                tools=[chat_tool_to_responses(self.OPENAI_PROBE_TOOL)],
                tool_choice="required",
            ))
            r_result["tools"] = bool(tool is not None and any(
                getattr(item, "type", "") == "function_call" for item in (tool.output or [])
            ))
            r_result["image"] = attempt("responses.image", lambda: responses(user_image)) is not None
            result["sampling"] = attempt(
                "responses.temperature", lambda: responses(user_text, temperature=0.5)
            ) is not None
        result["endpoints"][RESPONSES] = r_result

        text = attempt("chat_completions.text", lambda: completions(user_text))
        c_result = {"text": text is not None}
        if text is not None:
            tool = attempt("chat_completions.tools", lambda: completions(
                tool_prompt, tools=[self.OPENAI_PROBE_TOOL], tool_choice="required",
            ))
            c_result["tools"] = bool(
                tool is not None and tool.choices and tool.choices[0].message.tool_calls
            )
            c_result["image"] = attempt(
                "chat_completions.image", lambda: completions(user_image)
            ) is not None
        result["endpoints"][CHAT_COMPLETIONS] = c_result
        result["reasoning"] = reasoning
        return result

    def _openai_process_non_streaming_response(self, response, model_name=None, strict=False):
        """Processes OpenAI non-streamed response and returns ONE standardized dict.

        ``strict`` (official OpenAI API) raises :class:`OpenAIChatError` for a
        truncated or empty answer instead of returning an ``error`` key the
        thread would ignore.
        """
        _logger.info("Processing non-streaming OpenAI response.")
        if strict:
            return self._openai_strict_completion(response, model_name)
        try:
            choice = response.choices[0]
            message = choice.message
            result = {}

            if message.content:
                result["content"] = message.content

            if message.tool_calls:
                result["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": tc.type,
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in message.tool_calls
                ]

            if "content" in result or "tool_calls" in result:
                return result
            _logger.warning(
                "OpenAI non-streaming response had no content or tool calls.",
            )
            return {}  # Return empty dict if nothing to process

        except (AttributeError, IndexError, Exception) as e:
            _logger.exception("Error processing OpenAI non-streaming response")
            return {"error": f"Error processing response: {e}"}

    def _openai_strict_completion(self, response, model_name):
        choice = response.choices[0] if response.choices else None
        if choice is None:
            raise OpenAIChatError(
                _("OpenAI returned no choices for model %s.") % model_name,
                model=model_name, endpoint=CHAT_COMPLETIONS, code="empty_response",
            )
        message = choice.message
        tool_calls = [
            {
                "id": tc.id,
                "type": tc.type,
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            }
            for tc in (message.tool_calls or [])
        ]
        content = message.content or getattr(message, "refusal", None) or ""
        if choice.finish_reason == "length" and (tool_calls or not content):
            raise OpenAIChatError(
                _(
                    "OpenAI stopped the response for model %s early (max output tokens). "
                    "No tool was executed. Increase the maximum output tokens or lower "
                    "the reasoning effort."
                ) % model_name,
                model=model_name, endpoint=CHAT_COMPLETIONS,
                param="max_completion_tokens", code="incomplete:max_output_tokens",
            )
        result = {"finish_reason": choice.finish_reason}
        if content:
            result["content"] = content
        if tool_calls:
            result["tool_calls"] = tool_calls
        usage = getattr(response, "usage", None)
        if usage:
            details = getattr(usage, "completion_tokens_details", None)
            result["usage"] = {
                "input_tokens": usage.prompt_tokens,
                "output_tokens": usage.completion_tokens,
                "reasoning_tokens": getattr(details, "reasoning_tokens", None),
                "total_tokens": usage.total_tokens,
            }
        return result

    def _openai_process_streaming_response(self, response_stream, require_finish=False,
                                           model_name=None):
        """
        Processes OpenAI stream and yields standardized dicts for start_thread_loop.
        Yields: {'content': str} OR {'tool_calls': list} OR {'error': str}

        ``require_finish`` (official OpenAI API): a stream that ends without a
        finish reason was interrupted; its tool calls are not released and
        :class:`OpenAIChatError` is raised.
        """
        if require_finish:
            yield from self._openai_strict_stream(response_stream, model_name)
            return
        assembled_tool_calls = {}
        final_tool_calls_list = []
        stream_has_tools = False
        finish_reason = None

        try:
            for chunk in response_stream:
                choice = chunk.choices[0] if chunk.choices else None
                delta = choice.delta if choice else None
                chunk_finish_reason = choice.finish_reason if choice else None
                if chunk_finish_reason:
                    finish_reason = chunk_finish_reason

                if not delta:
                    continue

                if delta.content:
                    yield {"content": delta.content}

                if delta.tool_calls:
                    stream_has_tools = True
                    # index can be null, so we use a counter as fallback
                    call_counter = 0
                    for tool_call_chunk in delta.tool_calls:
                        index = tool_call_chunk.index or call_counter
                        assembled_tool_calls = self._update_openai_tool_call_chunk(
                            assembled_tool_calls,
                            tool_call_chunk,
                            index,
                        )
                        call_counter += 1
            if stream_has_tools:
                if finish_reason == "tool_calls" or (
                    finish_reason != "error" and assembled_tool_calls
                ):
                    for index, call_data in sorted(assembled_tool_calls.items()):
                        if call_data.get("_complete"):
                            tool_call_id = call_data.get("id").strip() or str(
                                uuid.uuid4(),
                            )
                            final_tool_calls_list.append(
                                {
                                    # Generate a UUID for id if it's empty, google apis don't give tool call id for example
                                    "id": tool_call_id,
                                    "type": call_data.get(
                                        "type",
                                        "function",
                                    ),  # Default type
                                    "function": {
                                        "name": call_data["function"]["name"],
                                        "arguments": call_data["function"]["arguments"],
                                    },
                                },
                            )
                        else:
                            yield {
                                "error": f"Received incomplete tool call data from provider for tool index {index}.",
                            }

                    if final_tool_calls_list:
                        yield {"tool_calls": final_tool_calls_list}
                    elif assembled_tool_calls:
                        _logger.warning(
                            "Stream indicated tool calls, but none were successfully assembled.",
                        )

                elif finish_reason != "error":
                    _logger.warning(
                        f"OpenAI stream had tool chunks but finished with reason '{finish_reason}'. Not yielding tool calls.",
                    )

        except Exception as e:
            yield {"error": f"Internal error processing stream: {e}"}

    def _update_openai_tool_call_chunk(self, tool_call_chunks, tool_call_chunk, index):
        """
        Helper to assemble fragmented tool calls from OpenAI stream chunks.
        (Keep this helper as it's essential for stream processing)
        """
        if index not in tool_call_chunks:
            tool_call_chunks[index] = {
                "id": tool_call_chunk.id,
                "type": tool_call_chunk.type,
                "function": {"name": "", "arguments": ""},
                "_complete": False,
            }

        current_call = tool_call_chunks[index]

        if tool_call_chunk.id:
            current_call["id"] = tool_call_chunk.id
        if tool_call_chunk.type:
            current_call["type"] = tool_call_chunk.type

        func_chunk = tool_call_chunk.function
        if func_chunk:
            if func_chunk.name:
                current_call["function"]["name"] = func_chunk.name
            if func_chunk.arguments:
                current_call["function"]["arguments"] += func_chunk.arguments

        # Use the common helper to determine completeness for OpenAI
        current_call["_complete"] = self._is_tool_call_complete(
            current_call["function"],
            expected_endings=("]", "}"),
        )

        return tool_call_chunks

    def _openai_strict_stream(self, response_stream, model_name):
        """Chat Completions stream for the official API.

        Tool-call fragments are assembled by index and only released when the
        stream reports a finish reason, so an interrupted stream never runs a
        half-received tool call.
        """
        calls = {}
        finish_reason = None
        for chunk in response_stream:
            choice = chunk.choices[0] if chunk.choices else None
            if not choice:
                continue
            if choice.finish_reason:
                finish_reason = choice.finish_reason
            delta = choice.delta
            if not delta:
                continue
            if delta.content:
                yield {"content": delta.content}
            elif getattr(delta, "refusal", None):
                yield {"content": delta.refusal}
            for position, fragment in enumerate(delta.tool_calls or []):
                index = fragment.index if fragment.index is not None else position
                call = calls.setdefault(
                    index, {"id": "", "type": "function", "name": "", "arguments": ""}
                )
                if fragment.id:
                    call["id"] = fragment.id
                if fragment.function and fragment.function.name:
                    call["name"] = fragment.function.name
                if fragment.function and fragment.function.arguments:
                    call["arguments"] += fragment.function.arguments
        if finish_reason is None:
            raise OpenAIChatError(
                _(
                    "The OpenAI stream for model %s ended before the response was "
                    "completed. No tool was executed; send the message again."
                ) % model_name,
                model=model_name, endpoint=CHAT_COMPLETIONS,
                code="stream_interrupted", retryable=True,
            )
        if calls and finish_reason == "length":
            raise OpenAIChatError(
                _(
                    "OpenAI stopped the response for model %s early (max output tokens). "
                    "No tool was executed."
                ) % model_name,
                model=model_name, endpoint=CHAT_COMPLETIONS,
                param="max_completion_tokens", code="incomplete:max_output_tokens",
            )
        tool_calls = []
        seen = set()
        for _index, call in sorted(calls.items()):
            if not call["id"] or not call["name"] or call["id"] in seen:
                raise OpenAIChatError(
                    _("OpenAI returned an incomplete tool call for model %s; no tool was executed.")
                    % model_name,
                    model=model_name, endpoint=CHAT_COMPLETIONS, code="incomplete_tool_call",
                )
            seen.add(call["id"])
            tool_calls.append({
                "id": call["id"],
                "type": call["type"],
                "function": {"name": call["name"], "arguments": call["arguments"] or "{}"},
            })
        if tool_calls:
            yield {"tool_calls": tool_calls}
        yield {"finish_reason": finish_reason}

    OPENAI_EMBEDDING_MODEL_LIMITS = {
        "text-embedding-3-small": {
            "max_input_tokens": 8192,
            "safe_input_tokens": 8191,
            "max_batch_size": 2048,
            "max_batch_tokens": 300000,
            "tokenizer": "cl100k_base",
            "source": "provider",
        },
        "text-embedding-3-large": {
            "max_input_tokens": 8192,
            "safe_input_tokens": 8191,
            "max_batch_size": 2048,
            "max_batch_tokens": 300000,
            "tokenizer": "cl100k_base",
            "source": "provider",
        },
        "text-embedding-ada-002": {
            "max_input_tokens": 8191,
            "safe_input_tokens": 8190,
            "max_batch_size": 2048,
            "max_batch_tokens": 300000,
            "tokenizer": "cl100k_base",
            "source": "provider",
        },
    }

    def openai_embedding_limits(self, model):
        """Return token and batch limits for OpenAI embedding models."""
        model_name = (model.name or "").strip().lower() if model else ""
        for prefix, limits in self.OPENAI_EMBEDDING_MODEL_LIMITS.items():
            if model_name == prefix or model_name.startswith(f"{prefix}-"):
                return dict(limits)
        return {
            "max_input_tokens": 8191,
            "safe_input_tokens": 8190,
            "max_batch_size": 2048,
            "max_batch_tokens": 300000,
            "tokenizer": "cl100k_base",
            "source": "provider",
        }

    def openai_embedding(self, texts, model=None):
        """Generate embeddings using OpenAI with structured non-sensitive error classification."""
        model = self.get_model(model, "embedding")
        try:
            response = self.client.embeddings.create(model=model.name, input=texts)
            return [r.embedding for r in response.data]
        except LLMEmbeddingError:
            raise
        except APIError as error:
            error_class, retryable = classify_embedding_exception(error)
            status = getattr(error, "status_code", None)
            body = getattr(error, "body", None)
            detail = body.get("error", body) if isinstance(body, dict) else {}
            detail = detail if isinstance(detail, dict) else {}
            provider_msg = redact(detail.get("message") or str(error))
            raise LLMEmbeddingError(
                _(
                    "OpenAI embedding failed for model %(model)s (%(error_class)s): %(msg)s"
                )
                % {
                    "model": model.name,
                    "error_class": error_class,
                    "msg": provider_msg,
                },
                error_class=error_class,
                retryable=retryable,
                model_name=model.name,
                details={
                    "status": status,
                    "code": detail.get("code"),
                    "param": detail.get("param"),
                },
            ) from None

    OPENAI_TRANSCRIBE_MAX_BYTES = 25 * 1024 * 1024
    OPENAI_TRANSCRIBE_SUFFIXES = (
        ".flac",
        ".mp3",
        ".mp4",
        ".mpeg",
        ".mpga",
        ".m4a",
        ".ogg",
        ".wav",
        ".webm",
    )
    OPENAI_TRANSCRIPTION_PATTERNS = ("whisper", "transcribe")
    OPENAI_BATCH_TRANSCRIBE_MODELS = frozenset({
        "whisper-1",
        "gpt-4o-transcribe",
        "gpt-4o-mini-transcribe",
        "gpt-4o-transcribe-diarize",
    })
    #: Models the Realtime API accepts for ``session.type = "transcription"``.
    #: whisper-1 is deliberately absent: it has no realtime delta stream here.
    #: ``gpt-4o-transcribe-diarize`` is batch only: ``/realtime/client_secrets``
    #: rejects it with ``invalid_value`` on ``session.audio.input.transcription.model``.
    #: The static list is a *should*; :meth:`llm.model.action_verify_live_transcription`
    #: records what the provider actually accepted.
    OPENAI_LIVE_TRANSCRIBE_MODELS = frozenset({
        "gpt-4o-transcribe",
        "gpt-4o-mini-transcribe",
        "gpt-4o-mini-transcribe-2025-12-15",
        "gpt-realtime-whisper",
        "gpt-live-transcribe",
        "gpt-transcribe",
    })
    #: Provider ``error.code`` / ``error.type`` values that mean "this model
    #: cannot open a realtime transcription session", as opposed to a bad key
    #: or a throttled account. Only these reject a model for live planning.
    OPENAI_LIVE_UNSUPPORTED_ERROR_CODES = frozenset({
        "model_not_found",
        "invalid_value",
        "unsupported_value",
        "unknown_parameter",
        "unsupported_parameter",
        "invalid_type",
    })
    #: Realtime-only models; ``/audio/transcriptions`` does not accept them.
    OPENAI_REALTIME_ONLY_MODELS = frozenset({
        "gpt-realtime-whisper",
        "gpt-live-transcribe",
    })
    #: The Realtime API only accepts 24 kHz PCM16 on the WebSocket transport.
    OPENAI_REALTIME_PCM_RATE = 24000
    #: Default TTL for client secrets (seconds). OpenAI allows 10..7200.
    OPENAI_REALTIME_SECRET_TTL = 600
    #: gpt-4o transcribe models reject verbose_json; whisper-1 still uses it
    #: for segment timestamps.
    OPENAI_VERBOSE_JSON_TRANSCRIBE_MODELS = frozenset({
        "whisper-1",
    })

    def openai_transcription_modes(self, model):
        """OpenAI batch vs live eligibility. Live is never inferred from STT use.

        Generic realtime chat/audio models are not STT-capable unless they are
        in ``OPENAI_LIVE_TRANSCRIBE_MODELS``.
        """
        name = (model.name or "").strip()
        lowered = name.lower()
        batch = (
            lowered in {item.lower() for item in self.OPENAI_BATCH_TRANSCRIBE_MODELS}
            or any(token in lowered for token in self.OPENAI_TRANSCRIPTION_PATTERNS)
        ) and lowered not in {item.lower() for item in self.OPENAI_REALTIME_ONLY_MODELS}
        live = lowered in {item.lower() for item in self.OPENAI_LIVE_TRANSCRIBE_MODELS}
        diarization = "diarize" in lowered
        return {
            "batch": batch,
            "live": live,
            "webrtc": live,
            "websocket": live,
            "diarization": diarization,
        }

    def openai_transcribe(
        self,
        audio,
        model=None,
        filename=None,
        content_type=None,
        language=None,
        prompt=None,
        stream=False,
        timestamps=True,
        diarization=False,
        **kwargs,
    ):
        """Transcribe in-memory audio through the OpenAI audio transcription API."""
        model = self.get_model(model, "transcription")
        if stream:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("Streaming speech-to-text is not implemented for this OpenAI model."),
            )
        if not isinstance(audio, (bytes, bytearray, memoryview)):
            raise LLMTranscriptionError(
                "invalid_audio",
                _("Transcription audio must be bytes or a seekable stream."),
            )
        audio_bytes = bytes(audio)
        if len(audio_bytes) > self.OPENAI_TRANSCRIBE_MAX_BYTES:
            raise LLMTranscriptionError(
                "size_limit",
                _("Audio exceeds the OpenAI transcription size limit."),
            )
        filename = self._openai_transcription_filename(filename, content_type)
        suffix = os.path.splitext(filename)[1].lower()
        if suffix and suffix not in self.OPENAI_TRANSCRIBE_SUFFIXES:
            raise LLMTranscriptionError(
                "unsupported_format",
                _("This audio format is not supported for OpenAI speech-to-text."),
            )
        lowered = (model.name or "").strip().lower()
        params = {
            "model": model.name,
            "file": (filename, audio_bytes, content_type or "application/octet-stream"),
        }
        if language:
            params["language"] = language
        if prompt:
            params["prompt"] = prompt
        if timestamps and lowered in {
            item.lower() for item in self.OPENAI_VERBOSE_JSON_TRANSCRIBE_MODELS
        }:
            params["response_format"] = "verbose_json"
            params["timestamp_granularities"] = ["segment"]
        else:
            params["response_format"] = "json"
        try:
            response = self.client.audio.transcriptions.create(**params)
        except LLMTranscriptionError:
            raise
        except AuthenticationError:
            raise LLMTranscriptionError(
                "authentication",
                _("OpenAI rejected the transcription credentials."),
            ) from None
        except RateLimitError:
            raise LLMTranscriptionError(
                "throttling",
                _("OpenAI is rate limiting speech-to-text requests."),
            ) from None
        except BadRequestError as error:
            raise self._openai_transcription_bad_request(error) from None
        except Exception:
            raise LLMTranscriptionError(
                "provider_failure",
                _("OpenAI speech-to-text failed."),
            ) from None
        return self._openai_normalize_transcription(response, model)

    def openai_transcribe_live_open(self, model=None, **kwargs):
        """Open a Realtime-eligible live transcription session.

        Browser and IoT clients should call ``transcribe_live_credentials`` and
        stream audio directly. This worker-local handle remains for tests and
        for capture sources that cannot hold a provider socket themselves.
        """
        model = self.get_model(model, "transcription")
        if (model.name or "").strip().lower() not in {
            item.lower() for item in self.OPENAI_LIVE_TRANSCRIBE_MODELS
        }:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("Model %s is not accepted for OpenAI Realtime transcription.")
                % model.name,
            )
        handle = create_live_session(self.env.cr.dbname, {
            "provider": "openai",
            "model_id": model.id,
            "model_name": model.name,
            "events": [],
            "resume_token": None,
        })
        return {
            "handle": handle,
            "transport": "openai_realtime",
            "model": model.name,
        }

    def openai_transcribe_live_append(self, handle, audio, model=None, **kwargs):
        record = get_live_session(self.env.cr.dbname, handle)
        record["buffer"].extend(audio)
        start_ms = int(kwargs.get("start_ms") or 0)
        end_ms = kwargs.get("end_ms")
        record.setdefault("events", []).append({
            "kind": "partial",
            "text": "",
            "start_ms": start_ms,
            "end_ms": end_ms,
            "speaker": None,
            "confidence": None,
            "alternatives": [],
        })
        return {"handle": handle, "buffered_bytes": len(record["buffer"])}

    def openai_transcribe_live_commit(self, handle, model=None, **kwargs):
        record = get_live_session(self.env.cr.dbname, handle)
        buffered = bytes(record.get("buffer") or b"")
        record["buffer"] = bytearray()
        pending = list(record.get("events") or [])
        record["events"] = []
        if buffered:
            pending.append({
                "kind": "final",
                "text": "",
                "start_ms": int(kwargs.get("start_ms") or 0),
                "end_ms": kwargs.get("end_ms"),
                "speaker": None,
                "confidence": None,
                "alternatives": [],
            })
        return {"handle": handle, "events": pending, "buffered_bytes": len(buffered)}

    def openai_transcribe_live_events(self, handle, model=None, **kwargs):
        record = get_live_session(self.env.cr.dbname, handle)
        events = list(record.get("events") or [])
        record["events"] = []
        return {"handle": handle, "events": events}

    def openai_transcribe_live_close(self, handle, model=None, **kwargs):
        close_live_session(self.env.cr.dbname, handle)
        return {"handle": handle, "closed": True}

    def openai_transcribe_live_credentials(self, model=None, transport="webrtc", language=None, **kwargs):
        """Issue an ephemeral OpenAI Realtime transcription token.

        The long-lived API key stays on the provider record. The client receives
        only ``client_secret.value`` and the realtime URL.
        """
        model = self.get_model(model, "transcription")
        if (model.name or "").strip().lower() not in {
            item.lower() for item in self.OPENAI_LIVE_TRANSCRIBE_MODELS
        }:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("Model %s is not accepted for OpenAI Realtime transcription.")
                % model.name,
                details={
                    "operation": "live_credentials",
                    "provider": "openai",
                    "model": model.name,
                    "transport": transport,
                    "provider_error_code": "not_in_live_matrix",
                    "retryable_class": "permanent",
                },
            )
        if transport not in ("webrtc", "websocket"):
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("OpenAI live transcription supports webrtc and websocket only."),
                details={
                    "operation": "live_credentials",
                    "provider": "openai",
                    "model": model.name,
                    "transport": transport,
                    "provider_error_code": "unsupported_transport",
                    "retryable_class": "permanent",
                },
            )
        created = self._openai_create_transcription_session(
            model, transport=transport, language=language,
        )
        # GA ``/realtime/client_secrets`` returns ``{"value", "expires_at",
        # "session"}``; the retired beta endpoint nested it as ``client_secret``.
        secret = created.get("client_secret") or {}
        token = created.get("value") or secret.get("value")
        if not token:
            raise LLMTranscriptionError(
                "provider_failure",
                _("OpenAI did not return a short-lived live transcription token."),
                details={
                    "operation": "live_credentials",
                    "provider": "openai",
                    "model": model.name,
                    "transport": transport,
                    "provider_error_code": "missing_client_secret",
                    "retryable_class": "transient",
                },
            )
        session = created.get("session") or {}
        self._openai_check_transcription_session_contract(
            session, model, transport=transport,
        )
        api_base = (self.api_base or "https://api.openai.com/v1").rstrip("/")
        if transport == "websocket":
            ws_base = api_base.replace("https://", "wss://").replace("http://", "ws://")
            url = "%s/realtime" % ws_base
        else:
            # Browsers POST their SDP offer here with ``Authorization: Bearer ek_…``.
            url = "%s/realtime/calls" % api_base
        session_id = session.get("id") or created.get("id")
        return {
            "token": token,
            "expires_at": created.get("expires_at") or secret.get("expires_at"),
            "url": url,
            "transport": transport,
            "session_id": session_id,
            "handle": session_id,
            "model": model.name,
            "input_audio_format": "pcm16",
            "sample_rate": self.OPENAI_REALTIME_PCM_RATE,
            # Sent by the client as ``session.update`` once connected so the
            # session is a transcription session even if the secret's attached
            # configuration is not applied by the transport.
            "session_update": self._openai_transcription_session_config(
                model, language=language,
            ),
        }

    def _openai_transcription_session_config(self, model, language=None):
        """Realtime ``session`` body for ``type: transcription``."""
        transcription = {"model": model.name}
        if language:
            code = str(language).split("_", 1)[0].split("-", 1)[0].lower()
            if (model.name or "").lower() == "gpt-live-transcribe":
                transcription["languages"] = [code]
            else:
                transcription["language"] = code
        turn_detection = {
            "type": "server_vad",
            "threshold": 0.5,
            "prefix_padding_ms": 300,
            "silence_duration_ms": 500,
        }
        if (model.name or "").lower() == "gpt-realtime-whisper":
            # VAD is not supported for this model; the client commits turns.
            turn_detection = None
        return {
            "type": "transcription",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": self.OPENAI_REALTIME_PCM_RATE},
                    "transcription": transcription,
                    "turn_detection": turn_detection,
                    "noise_reduction": {"type": "near_field"},
                }
            },
        }

    def _openai_check_transcription_session_contract(self, session, model, transport="webrtc"):
        """The secret must be bound to a *transcription* session for ``model``.

        A secret that opens a conversation session would connect, stream audio
        and never emit ``conversation.item.input_audio_transcription.*``: the
        client would look live while producing no transcript. Refusing here is
        what keeps planning and execution from diverging.
        """
        if not session:
            # Older/other-shaped answers omit the echo. Nothing to verify.
            return True
        session_type = session.get("type")
        if session_type and session_type != "transcription":
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("OpenAI opened a %s session instead of a transcription session.")
                % session_type,
                details={
                    "operation": "live_credentials",
                    "provider": "openai",
                    "model": model.name,
                    "transport": transport,
                    "provider_error_code": "session_type_mismatch",
                    "provider_error_param": "session.type",
                    "provider_message": str(session_type),
                    "retryable_class": "permanent",
                },
            )
        configured = (
            ((session.get("audio") or {}).get("input") or {}).get("transcription") or {}
        ).get("model")
        if configured and configured.lower() != (model.name or "").lower():
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("OpenAI bound the live session to %s rather than %s.")
                % (configured, model.name),
                details={
                    "operation": "live_credentials",
                    "provider": "openai",
                    "model": model.name,
                    "transport": transport,
                    "provider_error_code": "model_mismatch",
                    "provider_error_param": "session.audio.input.transcription.model",
                    "provider_message": str(configured),
                    "retryable_class": "permanent",
                },
            )
        return True

    def _openai_create_transcription_session(self, model, transport="webrtc", language=None):
        """POST /realtime/client_secrets. Isolated so tests can mock it."""
        import requests

        api_base = (self.api_base or "https://api.openai.com/v1").rstrip("/")
        url = "%s/realtime/client_secrets" % api_base
        body = {
            "expires_after": {
                "anchor": "created_at",
                "seconds": self.OPENAI_REALTIME_SECRET_TTL,
            },
            "session": self._openai_transcription_session_config(model, language=language),
        }
        details = {
            "operation": "live_credentials",
            "provider": "openai",
            "model": model.name,
            "transport": transport,
            "endpoint": "/realtime/client_secrets",
        }
        try:
            response = requests.post(
                url,
                json=body,
                headers={
                    "Authorization": "Bearer %s" % self.api_key,
                    "Content-Type": "application/json",
                },
                timeout=20,
            )
        except Exception as error:
            raise LLMTranscriptionError(
                "provider_failure",
                _("OpenAI live transcription credentials could not be requested."),
                details=dict(
                    details,
                    provider_error_type=type(error).__name__,
                    retryable_class="transient",
                ),
            ) from None
        if response.status_code >= 400:
            raise self._openai_live_session_error(response, details)
        try:
            return response.json()
        except ValueError:
            raise LLMTranscriptionError(
                "provider_failure",
                _("OpenAI live transcription session response was not JSON."),
                details=dict(
                    details,
                    http_status=response.status_code,
                    provider_error_code="invalid_json",
                    retryable_class="transient",
                ),
            ) from None

    def _openai_live_session_error(self, response, details):
        """Map a ``/realtime/client_secrets`` failure onto the STT error contract.

        The provider body is parsed for its structured ``error`` object (type,
        code, param, message) and only those fields travel on; the raw body,
        headers and key never do. The mapping is what decides whether a model is
        *rejected* (permanent capability refusal) or the call simply failed.
        """
        status = response.status_code
        error = {}
        try:
            body = response.json()
            if isinstance(body, dict) and isinstance(body.get("error"), dict):
                error = body["error"]
        except ValueError:
            error = {}
        request_id = None
        headers = getattr(response, "headers", None) or {}
        try:
            request_id = headers.get("x-request-id") or headers.get("X-Request-Id")
        except AttributeError:
            request_id = None
        details = dict(
            details,
            http_status=status,
            provider_error_type=error.get("type"),
            provider_error_code=error.get("code"),
            provider_error_param=error.get("param"),
            provider_message=error.get("message"),
            request_id=request_id,
        )
        if status in (401, 403):
            return LLMTranscriptionError(
                "authentication",
                _("OpenAI rejected the live transcription credentials."),
                details=dict(details, retryable_class="permanent"),
            )
        if status == 429:
            retry_after = None
            try:
                retry_after = int(float(headers.get("Retry-After") or 0)) * 1000 or None
            except (TypeError, ValueError, AttributeError):
                retry_after = None
            return LLMTranscriptionError(
                "throttling",
                _("OpenAI is rate limiting live transcription sessions."),
                retry_after_ms=retry_after,
                details=dict(details, retryable_class="transient"),
            )
        if status >= 500:
            return LLMTranscriptionError(
                "provider_failure",
                _("OpenAI live transcription session could not be created."),
                details=dict(details, retryable_class="transient"),
            )
        code = str(error.get("code") or "").lower()
        param = str(error.get("param") or "").lower()
        message = str(error.get("message") or "").lower()
        model_refused = (
            code in self.OPENAI_LIVE_UNSUPPORTED_ERROR_CODES
            and ("model" in param or "model" in message or not param)
        ) or ("model" in param and "transcription" in param)
        if status == 400 and (model_refused or "not supported" in message):
            return LLMTranscriptionError(
                "unsupported_capability",
                _("OpenAI does not accept this model for realtime transcription."),
                details=dict(details, retryable_class="permanent"),
            )
        if status == 400 and "language" in param:
            return LLMTranscriptionError(
                "unsupported_capability",
                _("OpenAI does not accept the requested live transcription language."),
                details=dict(details, retryable_class="permanent"),
            )
        # Other 4xx: our request shape is wrong or the account is misconfigured.
        # Permanent for this exact call, but nothing was learnt about the model.
        return LLMTranscriptionError(
            "provider_failure",
            _("OpenAI live transcription session could not be created."),
            retryable=False,
            details=dict(details, retryable_class="permanent"),
        )

    def _openai_transcription_filename(self, filename, content_type):
        name = os.path.basename(filename or "") if filename else ""
        name = name.replace("\\", "_").replace("/", "_").strip()
        if name in ("", ".", ".."):
            extension = {
                "audio/wav": ".wav",
                "audio/x-wav": ".wav",
                "audio/mpeg": ".mp3",
                "audio/mp3": ".mp3",
                "audio/mp4": ".m4a",
                "audio/ogg": ".ogg",
                "audio/webm": ".webm",
                "audio/flac": ".flac",
            }.get((content_type or "").lower(), ".wav")
            return f"audio{extension}"
        return name[:128]

    def _openai_transcription_bad_request(self, error):
        marker = str(getattr(error, "code", "") or "").lower()
        text = str(error).lower()
        if "response_format" in text:
            return LLMTranscriptionError(
                "unsupported_capability",
                _("This OpenAI model does not accept the requested transcription response format."),
            )
        if "format" in marker or "invalid file" in text or (
            "format" in text and "response_format" not in text
        ):
            return LLMTranscriptionError(
                "unsupported_format",
                _("This audio format is not supported for OpenAI speech-to-text."),
            )
        if "empty" in text:
            return LLMTranscriptionError(
                "empty_audio",
                _("Transcription requires audio bytes."),
            )
        if "too large" in text or "maximum" in text:
            return LLMTranscriptionError(
                "size_limit",
                _("Audio exceeds the OpenAI transcription size limit."),
            )
        return LLMTranscriptionError(
            "invalid_audio",
            _("OpenAI rejected the audio payload."),
        )

    def _openai_normalize_transcription(self, response, model):
        if hasattr(response, "model_dump"):
            data = response.model_dump()
        elif isinstance(response, dict):
            data = response
        else:
            data = {"text": getattr(response, "text", "")}
        duration = data.get("duration")
        duration_ms = None
        if duration is not None:
            try:
                duration_ms = int(float(duration) * 1000)
            except (TypeError, ValueError):
                duration_ms = None
        segments = []
        for item in data.get("segments") or []:
            if not isinstance(item, dict):
                continue
            start_ms = None
            end_ms = None
            if item.get("start") is not None:
                try:
                    start_ms = int(float(item["start"]) * 1000)
                except (TypeError, ValueError):
                    start_ms = None
            if item.get("end") is not None:
                try:
                    end_ms = int(float(item["end"]) * 1000)
                except (TypeError, ValueError):
                    end_ms = None
            confidence = None
            if item.get("avg_logprob") is not None:
                try:
                    confidence = max(0.0, min(1.0, math.exp(float(item["avg_logprob"]))))
                except (TypeError, ValueError, OverflowError):
                    confidence = None
            speaker = item.get("speaker") or item.get("speaker_label")
            alternatives = []
            for alternative in item.get("alternatives") or []:
                if isinstance(alternative, dict) and alternative.get("text") is not None:
                    alternatives.append(
                        {
                            "text": alternative.get("text"),
                            "confidence": alternative.get("confidence"),
                        }
                    )
            segments.append(
                {
                    "text": item.get("text") or "",
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "speaker": speaker,
                    "confidence": confidence,
                    "alternatives": alternatives,
                }
            )
        request_id = (
            data.get("id")
            or getattr(response, "id", None)
            or getattr(response, "_request_id", None)
        )
        return {
            "text": data.get("text") or "",
            "language": data.get("language"),
            "duration_ms": duration_ms,
            "segments": segments,
            "provider_request_id": request_id,
            "model_version": getattr(model, "name", None) or data.get("model"),
        }

    def openai_models(self, model_id=None):
        """List available OpenAI models"""
        if model_id:
            model = self.client.models.retrieve(model_id)
            yield self._openai_parse_model(model)
        else:
            models = self.client.models.list()
            for model in models.data:
                parsed = self._openai_parse_model(model)
                tags = parsed["details"].get("capabilities") or []
                if "unsupported" in tags:
                    # Speech, image, realtime, moderation... have no Odoo
                    # adapter here; listing them would only offer dead models.
                    continue
                yield parsed

    # OpenAI API doesn't expose capabilities - use pattern matching
    OPENAI_VISION_PATTERNS = (
        "gpt-4o",
        "gpt-4-turbo",
        "gpt-4.1",
        "gpt-4-vision",
        "gpt-5",
        "o1",
        "o3",
    )

    #: Kinds this provider has no Odoo chat adapter for; never offered as chat.
    #: Audio chat is chat-capable via Chat Completions (MH-1329); realtime
    #: duplex voice is MH-1330 and stays unsupported here.
    OPENAI_UNSUPPORTED_KINDS = frozenset({
        KIND_SPEECH,
        KIND_IMAGE,
        KIND_REALTIME,
        KIND_MODERATION,
        KIND_SEARCH,
        KIND_COMPLETION,
    })

    def openai_model_capability_tags(self, capabilities):
        """``details['capabilities']`` tags for one registry entry."""
        if capabilities.chat_capable and capabilities.verified:
            tags = ["chat"]
            if capabilities.vision:
                tags.append("multimodal")
            if getattr(capabilities, "direct_audio_chat", False):
                tags.append("direct_audio_chat")
            if capabilities.function_tools or capabilities.cc_function_tools != "never":
                tags.append("function_calling")
            if capabilities.reasoning:
                tags.append("reasoning")
            return tags
        if capabilities.kind == KIND_EMBEDDING:
            return ["embedding"]
        if capabilities.kind == KIND_TRANSCRIPTION:
            return ["transcription"]
        if capabilities.kind in self.OPENAI_UNSUPPORTED_KINDS:
            return ["unsupported", capabilities.kind]
        return ["unverified"]

    def _openai_parse_model(self, model):
        if self.service == "openai" and self._openai_uses_capability_routing():
            capabilities = lookup(model.id)
            return {
                "name": model.id,
                "details": {
                    "id": model.id,
                    "capabilities": self.openai_model_capability_tags(capabilities),
                    "openai_capabilities": capabilities.to_dict(),
                    **model.model_dump(),
                },
            }
        return self._openai_parse_model_by_pattern(model)

    def _openai_parse_model_by_pattern(self, model):
        """Name-pattern discovery kept for OpenAI-compatible hosts."""
        capabilities = ["chat"]
        model_id_lower = model.id.lower()

        if "text-embedding" in model_id_lower or "embedding" in model_id_lower:
            capabilities = ["embedding"]
        elif any(p in model_id_lower for p in self.OPENAI_TRANSCRIPTION_PATTERNS):
            capabilities = ["transcription"]
        elif any(p in model_id_lower for p in self.OPENAI_VISION_PATTERNS):
            capabilities = ["chat", "multimodal"]

        return {
            "name": model.id,
            "details": {
                "id": model.id,
                "capabilities": capabilities,
                **model.model_dump(),
            },
        }

    def _determine_model_use(self, name, capabilities):
        if self.service == "openai":
            lowered = (name or "").lower()
            if any(token in lowered for token in self.OPENAI_TRANSCRIPTION_PATTERNS):
                return "transcription"
            if "unsupported" in (capabilities or []):
                return "unsupported"
            if "unverified" in (capabilities or []):
                return "unverified"
        return super()._determine_model_use(name, capabilities)

    def _validate_and_clean_messages(self, messages):
        """
        Validate and clean messages to ensure proper tool message structure for OpenAI.

        This method uses the OpenAIMessageValidator class to check that all tool messages
        have a preceding assistant message with matching tool_calls, and removes any
        tool messages that don't meet this requirement to avoid API errors.

        Args:
            messages (list): List of messages to validate and clean

        Returns:
            list: Cleaned list of messages
        """
        # Hardcoded value for verbose logging
        verbose_logging = False

        validator = OpenAIMessageValidator(
            messages,
            logger=_logger,
            verbose_logging=verbose_logging,
        )
        return validator.validate_and_clean()

    def openai_media_capabilities(self, model=None):
        """Fine-grained media contract for OpenAI chat models."""
        if not model:
            return {}
        media = {
            "image": model.model_use == "multimodal",
            "pdf": model.model_use == "multimodal",
            "text_file": True,
            "direct_audio_chat": False,
            "realtime_voice": False,
            "chat_endpoint": None,
            "tools_with_direct_audio": False,
        }
        if not self._openai_uses_capability_routing():
            return media
        capabilities = model._openai_capabilities()
        endpoint = None
        try:
            endpoint = self._openai_select_endpoint(
                capabilities,
                getattr(model, "openai_endpoint", None) or "auto",
                has_tools=False,
                effort=getattr(model, "openai_reasoning_effort", None) or None,
            )
        except Exception:
            # Capability UI must not crash when a model is unverified or
            # Responses-only; leave chat_endpoint unset and fall back below.
            if capabilities.supports_endpoint(CHAT_COMPLETIONS):
                endpoint = CHAT_COMPLETIONS
            elif capabilities.supports_endpoint(RESPONSES):
                endpoint = RESPONSES
        media.update(
            {
                "image": bool(capabilities.vision),
                # Native file/PDF blocks are accepted on both chat endpoints for
                # vision-capable models; Responses maps them to input_file.
                "pdf": bool(capabilities.vision),
                "text_file": True,
                "direct_audio_chat": bool(
                    getattr(capabilities, "direct_audio_chat", False)
                    and endpoint == CHAT_COMPLETIONS
                ),
                "realtime_voice": capabilities.kind == KIND_REALTIME,
                "chat_endpoint": endpoint,
                "tools_with_direct_audio": bool(
                    getattr(capabilities, "direct_audio_chat", False)
                    and capabilities.tools_supported(CHAT_COMPLETIONS)
                ),
            }
        )
        return media

    def openai_format_messages(self, messages, system_prompt=None, model=None):
        """Format messages for OpenAI API

        Args:
            messages: mail.message recordset to format
            system_prompt: Optional system prompt (deprecated, use prepend_messages)
            model: llm.model record (to determine if multimodal)

        Returns:
            List of formatted messages in OpenAI-compatible format
        """
        media = model.get_media_capabilities() if model else {}
        is_multimodal = bool(media.get("image") or media.get("pdf"))
        if model and not is_multimodal and self._openai_uses_capability_routing():
            is_multimodal = model._openai_capabilities().vision
        is_audio_model = bool(media.get("direct_audio_chat"))
        # Never claim audio on Responses — the converter rejects input_audio.
        if media.get("chat_endpoint") == RESPONSES:
            is_audio_model = False
        formatted_messages = []

        if system_prompt:
            formatted_messages.append({"role": "system", "content": system_prompt})

        for message in messages:
            formatted_message = self._dispatch(
                "format_message",
                record=message,
                is_multimodal=is_multimodal,
                is_audio_model=is_audio_model,
            )
            if formatted_message:
                formatted_messages.append(formatted_message)

        result_messages = self._validate_and_clean_messages(formatted_messages)

        return result_messages

    def openai_upload_file(self, file_tuple, purpose="fine-tune"):
        """Upload a file to OpenAI"""
        response = self.client.files.create(file=file_tuple, purpose=purpose)
        return response

    def openai_create_training_job(
        self,
        training_file_id,
        model_name,
        hyperparameters=None,
    ):
        """Create an OpenAI fine-tuning job."""
        self.ensure_one()

        hyperparameters = hyperparameters or {}
        hyperparams_cleaned = {
            k: v for k, v in hyperparameters.items() if v is not None
        }

        response = self.client.fine_tuning.jobs.create(
            training_file=training_file_id,
            model=model_name,
            # Pass None if cleaned dict is empty, otherwise pass the dict
            hyperparameters=hyperparams_cleaned if hyperparams_cleaned else None,
        )
        _logger.info(
            f"Fine-tuning job created successfully for provider '{self.name}'. Job ID: {response.id}",
        )
        return response

    def openai_retrieve_training_job(self, job_id):
        """Retrieve an OpenAI fine-tuning job."""
        self.ensure_one()
        response = self.client.fine_tuning.jobs.retrieve(job_id)
        return response

    def openai_cancel_training_job(self, job_id):
        """Cancel an OpenAI fine-tuning job."""
        self.ensure_one()
        response = self.client.fine_tuning.jobs.cancel(job_id)
        return response

    def openai_validate_datasets(self, job):
        """Validate datasets for training"""
        if not job.dataset_ids:
            raise UserError(
                f"Job '{job.name}': Please select at least one dataset before validating.",
            )

        for dataset in job.dataset_ids:
            result = dataset.validate_dataset()
            if not result["valid"]:
                raise UserError(
                    f"Validation failed for job '{job.name}':\nDataset '{dataset.name}': {result['message']}",
                )

        return True

    def openai_start_training_job(self, job):
        """Start a training job with the provider."""
        self.ensure_one()

        if not job.dataset_ids:
            raise UserError(f"Job '{self.name}': No datasets linked for preparation.")

        final_combined_bytes = self._openai_get_combined_content_bytes(job)

        if not final_combined_bytes:
            raise UserError(
                f"Job '{job.name}': Combined content from all datasets is empty after processing.",
            )

        # Create a filename for the upload (e.g., based on job name or dataset name)
        upload_filename = f"{job.name or 'job'}_combined_datasets.jsonl"

        file_obj = io.BytesIO(final_combined_bytes)
        file_tuple = (upload_filename, file_obj)

        file_upload_response = job.provider_id.upload_file(
            file_tuple,
            purpose="fine-tune",
        )
        training_file_id = file_upload_response.id

        # hyperparameters is a Json field, already a dict
        hyperparameters = job.hyperparameters or {}

        training_job_response = job.provider_id.create_training_job(
            training_file_id=training_file_id,
            model_name=job.base_model_id.name,
            hyperparameters=hyperparameters,
        )

        return {
            "training_job_id": training_job_response.id,
        }

    @api.model
    def _openai_get_combined_content_bytes(self, job):
        """Get combined content bytes for OpenAI"""
        all_datasets_bytes = []
        dataset_names = []
        for dataset in job.dataset_ids:
            content_bytes = dataset._get_combined_content_bytes()
            if content_bytes:
                all_datasets_bytes.append(content_bytes)
                dataset_names.append(dataset.name)
            else:
                _logger.warning(
                    f"Dataset '{dataset.name}' for job '{job.name}' resulted in empty content, skipping.",
                )

        if not all_datasets_bytes:
            raise UserError(
                f"Job '{job.name}': No valid content found in any linked dataset.",
            )

        final_combined_bytes = b"".join(all_datasets_bytes)

        if not final_combined_bytes:
            raise UserError(
                f"Job '{self.name}': Combined content from all datasets is empty after processing.",
            )

        return final_combined_bytes

    def openai_check_training_job_status(self, job):
        """Check the status of a training job with the provider."""
        self.ensure_one()
        response = job.provider_id.retrieve_training_job(job_id=job.external_job_id)
        state_to_return = OPENAI_TO_ODOO_STATE_MAPPING.get(response.status)
        model_dump = response.model_dump()
        if response.status == "succeeded":
            models_data = job.provider_id.list_models(
                model_id=response.fine_tuned_model,
            )
            for model_data in models_data:
                details = model_data.get("details", {})
                name = model_data.get("name") or details.get("id")

                if not name:
                    continue

                # Determine model use and capabilities
                capabilities = details.get("capabilities", ["chat"])
                model_use = job.provider_id._determine_model_use(name, capabilities)

                vals = {
                    "name": name,
                    "model_use": model_use,
                    "details": details,
                    "provider_id": job.provider_id.id,
                    "active": True,
                }
                model_exists = self.env["llm.model"].search([("name", "=", name)])
                if not model_exists:
                    result = self.env["llm.model"].create(vals)
                else:
                    result = model_exists

                return {
                    "state": state_to_return,
                    "result_model_id": result.id,
                    "trained_model_name": response.fine_tuned_model,
                    "response": model_dump,
                }

        return {
            "state": state_to_return,
            "response": model_dump,
        }
