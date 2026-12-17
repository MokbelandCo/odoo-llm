import collections.abc
import json
import logging
from datetime import datetime

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..utils.embedding_limits import (
    DEFAULT_FALLBACK_MAX_BATCH_SIZE,
    DEFAULT_FALLBACK_MAX_BATCH_TOKENS,
    DEFAULT_FALLBACK_MAX_INPUT_TOKENS,
    DEFAULT_FALLBACK_SAFE_INPUT_TOKENS,
    LLMEmbeddingError,
    has_meaningful_text,
)

_logger = logging.getLogger(__name__)

_AI_LOG_LIMIT = 100000
_AI_SECRET_KEYS = frozenset({
    "api_key",
    "token",
    "authorization",
    "client_secret",
    "access_token",
    "refresh_token",
    "secret",
    "encrypted_content",
})


def _ai_jsonable(value, depth=0):
    """A log-safe copy. Secrets and audio bytes are not written out."""
    if depth > 8:
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return {"bytes": len(value)}
    if isinstance(value, dict):
        safe = {}
        for key, item in value.items():
            if str(key).lower() in _AI_SECRET_KEYS:
                safe[key] = "***"
            else:
                safe[key] = _ai_jsonable(item, depth + 1)
        return safe
    if isinstance(value, (list, tuple)):
        return [_ai_jsonable(item, depth + 1) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "_name") and hasattr(value, "ids"):
        return {"model": value._name, "ids": list(value.ids)}
    return str(value)


def _ai_dump(value):
    try:
        text = json.dumps(_ai_jsonable(value), ensure_ascii=False, indent=2, default=str)
    except Exception:
        text = str(value)
    if len(text) > _AI_LOG_LIMIT:
        return text[:_AI_LOG_LIMIT] + "\n...[truncated]"
    return text


def _is_ai_stream(value):
    return isinstance(value, collections.abc.Iterator) and not isinstance(
        value, (str, bytes, dict, list, tuple)
    )

from .llm_transcription import (
    LLMTranscriptionError,
    LIVE_TRANSPORTS,
    close_live_session,
    create_live_session,
    inspect_audio_container,
    normalize_live_credentials,
    normalize_live_events,
    normalize_transcription_result,
    require_audio_bytes,
)


class LLMProvider(models.Model):
    _name = "llm.provider"
    _inherit = ["mail.thread"]
    _description = "LLM Provider"

    name = fields.Char(required=True)
    service = fields.Selection(
        selection=lambda self: self._selection_service(),
        required=True,
    )
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        "res.company",
        string="Company",
        required=True,
        default=lambda self: self.env.company,
    )
    api_key = fields.Char()
    api_base = fields.Char()
    model_ids = fields.One2many("llm.model", "provider_id", string="Models")

    @api.constrains("name")
    def _check_unique_name(self):
        other_providers = self.search([("id", "not in", self.ids)])
        existing_names_lower = [p.name.lower() for p in other_providers if p.name]
        for record in self:
            if record.name and record.name.lower() in existing_names_lower:
                raise ValidationError(
                    _("The provider name must be unique (case-insensitive)."),
                )

        return True

    @property
    def client(self):
        """Get client instance using dispatch pattern"""
        return self._dispatch("get_client")

    def _dispatch(self, method, *args, record=None, **kwargs):
        """Dispatch method call to appropriate service implementation on self or a given record."""
        if not self.service:
            raise UserError(_("Provider service not configured"))

        service_method = f"{self.service}_{method}"
        record = record if record else self
        record_name = record._name

        if not hasattr(record, service_method):
            raise NotImplementedError(
                _("Method '%s' not implemented for service '%s' on target '%s'")
                % (method, self.service, record_name),
            )

        return getattr(record, service_method)(*args, **kwargs)

    def _log_ai(self, direction, operation, model, payload, stream=False):
        """Write one AI request or response. Failures here never affect the call."""
        try:
            model_name = model.name if model else "(default)"
            _logger.info(
                "AI model %s provider=%s model=%s operation=%s%s\n%s",
                direction,
                self.name,
                model_name,
                operation,
                " stream=1" if stream else "",
                _ai_dump(payload),
            )
        except Exception:
            _logger.warning("AI model %s log failed for %s", direction, operation)

    def _log_mail_messages(self, messages):
        if not messages:
            return []
        rows = []
        for message in messages:
            rows.append({
                "id": message.id,
                "role": getattr(message, "llm_role", None),
                "body": message.body or "",
            })
        return rows

    def _log_tools(self, tools):
        if not tools:
            return []
        return [{"id": tool.id, "name": tool.name} for tool in tools]

    def _finish_ai(self, operation, model, result):
        if _is_ai_stream(result):
            return self._log_ai_stream(operation, model, result)
        self._log_ai("response", operation, model, result)
        return result

    def _log_ai_stream(self, operation, model, chunks):
        collected = []
        try:
            for chunk in chunks:
                collected.append(chunk)
                yield chunk
        finally:
            self._log_ai("response", operation, model, collected, stream=True)

    def _call_ai(self, operation, model, request, call):
        self._log_ai("request", operation, model, request)
        try:
            result = call()
        except Exception as error:
            self._log_ai("response", operation, model, {
                "error": type(error).__name__,
                "message": str(error),
            })
            raise
        return self._finish_ai(operation, model, result)

    @api.model
    def _selection_service(self):
        """Get all available services from provider implementations"""
        services = []
        for provider in self._get_available_services():
            services.append(provider)
        return services

    @api.model
    def _get_available_services(self):
        """Hook method for registering provider services"""
        return []

    def chat(
        self,
        messages,
        model=None,
        stream=False,
        tools=None,
        prepend_messages=None,
        **kwargs,
    ):
        """Send chat messages using this provider.

        Args:
            messages: mail.message recordset (Odoo records) to send
            model: Optional specific model to use
            stream: Whether to stream the response
            tools: llm.tool recordset of available tools
            prepend_messages: List of pre-formatted message dicts to prepend (e.g., system prompts)
            **kwargs: Additional provider-specific parameters

        Returns:
            Generator yielding response chunks if streaming, else complete response
        """
        # Hook: allow extensions to modify prepend_messages (e.g., add tool consent)
        prepend_messages = self._prepare_prepend_messages(prepend_messages, tools)

        # Normalize prepend_messages for the specific provider format
        prepend_messages = self._dispatch(
            "normalize_prepend_messages",
            prepend_messages,
        )

        return self._call_ai(
            "chat",
            model,
            {
                "stream": bool(stream),
                "tools": self._log_tools(tools),
                "prepend_messages": prepend_messages,
                "messages": self._log_mail_messages(messages),
            },
            lambda: self._dispatch(
                "chat",
                messages,
                model=model,
                stream=stream,
                tools=tools,
                prepend_messages=prepend_messages,
                **kwargs,
            ),
        )

    def _prepare_prepend_messages(self, prepend_messages, tools):
        """Hook for extensions to modify prepend messages before sending to provider.

        Override in extension modules (e.g., llm_tool for consent injection).

        Args:
            prepend_messages: List of pre-formatted message dicts (e.g., system prompts)
            tools: llm.tool recordset of available tools

        Returns:
            List of message dicts to prepend to the conversation
        """
        return prepend_messages or []

    def _extract_content_text(self, content):
        """Extract plain text from message content.

        Handles both string and OpenAI list formats:
        - String: "hello" → "hello"
        - List: [{"type": "text", "text": "hello"}] → "hello"

        Args:
            content: Message content (string or list format)

        Returns:
            str: Plain text content
        """
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                item.get("text", "")
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            )
        return ""

    def _embedding_limits_for_model(self, model):
        """Return provider-specific embedding limits for ``model`` or conservative defaults."""
        self.ensure_one()
        method = getattr(self, f"{self.service}_embedding_limits", None)
        if method:
            return method(model)
        return {
            "max_input_tokens": DEFAULT_FALLBACK_MAX_INPUT_TOKENS,
            "safe_input_tokens": DEFAULT_FALLBACK_SAFE_INPUT_TOKENS,
            "max_batch_size": DEFAULT_FALLBACK_MAX_BATCH_SIZE,
            "max_batch_tokens": DEFAULT_FALLBACK_MAX_BATCH_TOKENS,
            "tokenizer": None,
            "source": "fallback",
        }

    def _validate_embedding_inputs(self, texts, model=None):
        """Defensive pre-provider check enforcing nonempty inputs and token/batch limits."""
        self.ensure_one()
        resolved_model = self.get_model(model, "embedding")
        if isinstance(texts, str):
            items = [texts]
        elif isinstance(texts, (list, tuple)):
            items = list(texts)
        else:
            raise LLMEmbeddingError(
                _("Embedding input must be a string or a list of strings."),
                error_class="invalid_input",
                retryable=False,
                model_name=resolved_model.name,
            )

        if not items:
            raise LLMEmbeddingError(
                _("Embedding input list cannot be empty."),
                error_class="invalid_input",
                retryable=False,
                model_name=resolved_model.name,
            )

        limits = resolved_model.get_embedding_limits()
        max_input_tokens = limits["max_input_tokens"]
        max_batch_size = limits["max_batch_size"]
        max_batch_tokens = limits.get("max_batch_tokens")

        if len(items) > max_batch_size:
            raise LLMEmbeddingError(
                _(
                    "Embedding batch size %d exceeds maximum %d for model %s."
                )
                % (len(items), max_batch_size, resolved_model.name),
                error_class="batch_limit",
                retryable=False,
                model_name=resolved_model.name,
                details={"batch_size": len(items), "max_batch_size": max_batch_size},
            )

        total_tokens = 0
        for idx, item in enumerate(items):
            if not has_meaningful_text(item):
                raise LLMEmbeddingError(
                    _(
                        "Embedding input[%d] for model %s is empty or whitespace-only."
                    )
                    % (idx, resolved_model.name),
                    error_class="invalid_input",
                    retryable=False,
                    model_name=resolved_model.name,
                    details={"index": idx},
                )
            tok_count = resolved_model.count_embedding_tokens(item)
            if tok_count > max_input_tokens:
                raise LLMEmbeddingError(
                    _(
                        "Embedding input[%d] for model %s has %d tokens, exceeding the maximum of %d tokens."
                    )
                    % (idx, resolved_model.name, tok_count, max_input_tokens),
                    error_class="input_too_long",
                    retryable=False,
                    model_name=resolved_model.name,
                    details={
                        "index": idx,
                        "tokens": tok_count,
                        "max_input_tokens": max_input_tokens,
                    },
                )
            total_tokens += tok_count

        if max_batch_tokens and total_tokens > max_batch_tokens:
            raise LLMEmbeddingError(
                _(
                    "Embedding batch for model %s totals %d tokens, exceeding the batch limit of %d tokens."
                )
                % (resolved_model.name, total_tokens, max_batch_tokens),
                error_class="batch_limit",
                retryable=False,
                model_name=resolved_model.name,
                details={
                    "total_tokens": total_tokens,
                    "max_batch_tokens": max_batch_tokens,
                },
            )

        return resolved_model

    def embedding(self, texts, model=None):
        """Generate embeddings using this provider"""
        resolved_model = self._validate_embedding_inputs(texts, model=model)
        return self._call_ai(
            "embedding",
            resolved_model,
            {"texts_count": 1 if isinstance(texts, str) else len(texts)},
            lambda: self._dispatch("embedding", texts, model=resolved_model),
        )

    def generate(self, input_data, model=None, stream=False, **kwargs):
        """Generate content using this provider

        Args:
            input_data: Input data for generation (could be text, prompt, or structured data)
            model: Optional specific model to use
            stream: Whether to stream the response
            **kwargs: Additional provider-specific parameters

        Returns:
            tuple: (output_dict, urls_list) where:
                - output_dict: Dictionary containing provider-specific output data
                - urls_list: List of dictionaries with URL metadata
        """
        return self._call_ai(
            "generate",
            model,
            {"stream": bool(stream), "input": input_data},
            lambda: self._dispatch(
                "generate",
                input_data,
                model=model,
                stream=stream,
                **kwargs,
            ),
        )

    def transcribe(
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
        """Transcribe in-memory audio using this provider.

        Input is bytes or a seekable stream. Application storage references
        never enter provider modules. Results and errors are normalized to the
        core STT contract; provider-native objects do not escape adapters.
        """
        self.ensure_one()
        model = self.get_model(model, "transcription")
        if model.model_use != "transcription":
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("Model %s is not a speech-to-text model.") % model.name,
            )
        audio_bytes = require_audio_bytes(audio)
        inspect_audio_container(audio_bytes, content_type=content_type, filename=filename)
        self._log_ai("request", "transcribe", model, {
            "filename": filename,
            "content_type": content_type,
            "language": language,
            "prompt": prompt,
            "audio_bytes": len(audio_bytes),
            "timestamps": timestamps,
            "diarization": diarization,
            "stream": bool(stream),
        })
        try:
            try:
                result = self._dispatch(
                    "transcribe",
                    audio_bytes,
                    model=model,
                    filename=filename,
                    content_type=content_type,
                    language=language,
                    prompt=prompt,
                    stream=stream,
                    timestamps=timestamps,
                    diarization=diarization,
                    **kwargs,
                )
            except Exception as error:
                self._log_ai("response", "transcribe", model, {
                    "error": type(error).__name__,
                    "message": str(error),
                })
                raise
        except LLMTranscriptionError:
            raise
        except NotImplementedError:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("This provider does not support speech-to-text."),
            ) from None
        except UserError:
            raise
        except Exception:
            raise LLMTranscriptionError(
                "provider_failure",
                _("Speech-to-text failed for this provider."),
            ) from None
        normalized = normalize_transcription_result(result)
        self._log_ai("response", "transcribe", model, normalized)
        return normalized

    def transcribe_live_open(self, model=None, **kwargs):
        """Open a live transcription session for ``model``."""
        self.ensure_one()
        model = self.get_model(model, "transcription")
        if model.model_use != "transcription" or not model.supports_live_transcription:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("Model %s does not support live transcription.") % model.name,
            )
        try:
            result = self._dispatch("transcribe_live_open", model=model, **kwargs)
        except LLMTranscriptionError:
            raise
        except NotImplementedError:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("This provider does not support live transcription."),
            ) from None
        except UserError:
            raise
        except Exception:
            raise LLMTranscriptionError(
                "provider_failure",
                _("Live transcription could not be started."),
            ) from None
        if isinstance(result, dict) and result.get("handle"):
            return result
        handle = create_live_session(self.env.cr.dbname, {"model_id": model.id})
        return {"handle": handle}

    def transcribe_live_append(self, handle, audio, model=None, **kwargs):
        self.ensure_one()
        model = self.get_model(model, "transcription")
        audio_bytes = require_audio_bytes(audio)
        try:
            return self._dispatch(
                "transcribe_live_append",
                handle,
                audio_bytes,
                model=model,
                **kwargs,
            )
        except LLMTranscriptionError:
            raise
        except NotImplementedError:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("This provider does not support live transcription."),
            ) from None
        except UserError:
            raise
        except Exception:
            raise LLMTranscriptionError(
                "provider_failure",
                _("Live transcription could not append audio."),
            ) from None

    def transcribe_live_commit(self, handle, model=None, **kwargs):
        self.ensure_one()
        model = self.get_model(model, "transcription")
        try:
            result = self._dispatch(
                "transcribe_live_commit", handle, model=model, **kwargs
            )
        except LLMTranscriptionError:
            raise
        except NotImplementedError:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("This provider does not support live transcription."),
            ) from None
        except UserError:
            raise
        except Exception:
            raise LLMTranscriptionError(
                "provider_failure",
                _("Live transcription could not be committed."),
            ) from None
        events = result.get("events") if isinstance(result, dict) else result
        return {"events": normalize_live_events(events), "handle": handle}

    def transcribe_live_events(self, handle, model=None, **kwargs):
        self.ensure_one()
        model = self.get_model(model, "transcription")
        try:
            result = self._dispatch(
                "transcribe_live_events", handle, model=model, **kwargs
            )
        except LLMTranscriptionError:
            raise
        except NotImplementedError:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("This provider does not support live transcription."),
            ) from None
        except UserError:
            raise
        except Exception:
            raise LLMTranscriptionError(
                "provider_failure",
                _("Live transcription events could not be read."),
            ) from None
        events = result.get("events") if isinstance(result, dict) else result
        return {"events": normalize_live_events(events), "handle": handle}

    def transcribe_live_close(self, handle, model=None, **kwargs):
        self.ensure_one()
        model = self.get_model(model, "transcription") if model else None
        try:
            result = self._dispatch(
                "transcribe_live_close", handle, model=model, **kwargs
            )
        except LLMTranscriptionError:
            raise
        except NotImplementedError:
            close_live_session(self.env.cr.dbname, handle)
            return {"handle": handle, "closed": True}
        except UserError:
            raise
        except Exception:
            raise LLMTranscriptionError(
                "provider_failure",
                _("Live transcription could not be closed."),
            ) from None
        close_live_session(self.env.cr.dbname, handle)
        return result if isinstance(result, dict) else {"handle": handle, "closed": True}

    def transcribe_live_credentials(self, model=None, transport="webrtc", **kwargs):
        """Issue short-lived credentials so a client can talk to the provider."""
        self.ensure_one()
        model = self.get_model(model, "transcription")
        if model.model_use != "transcription" or not model.supports_live_transcription:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("Model %s does not support live transcription.") % model.name,
            )
        if transport not in LIVE_TRANSPORTS:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("Live transcription requires a webrtc or websocket transport."),
            )
        try:
            result = self._dispatch(
                "transcribe_live_credentials",
                model=model,
                transport=transport,
                **kwargs,
            )
        except LLMTranscriptionError:
            raise
        except NotImplementedError:
            raise LLMTranscriptionError(
                "unsupported_capability",
                _("This provider does not issue client live-transcription credentials."),
            ) from None
        except UserError:
            raise
        except Exception:
            raise LLMTranscriptionError(
                "provider_failure",
                _("Live transcription credentials could not be issued."),
            ) from None
        return normalize_live_credentials(result)

    def _transcription_modes_for_model(self, model):
        """Return speech-mode flags for ``model``. Live is never inferred from use."""
        self.ensure_one()
        method = getattr(self, "%s_transcription_modes" % self.service, None)
        if method:
            return method(model)
        if model.model_use == "transcription":
            return {
                "batch": True,
                "live": False,
                "webrtc": False,
                "websocket": False,
                "diarization": False,
            }
        return {
            "batch": False,
            "live": False,
            "webrtc": False,
            "websocket": False,
            "diarization": False,
        }

    def list_models(self, model_id=None):
        """List available models from the provider"""
        return self._dispatch("models", model_id=model_id)

    def action_fetch_models(self):
        """Fetch models from provider and open import wizard"""
        self.ensure_one()

        # Create wizard first so it has an ID
        wizard = self.env["llm.fetch.models.wizard"].create(
            {
                "provider_id": self.id,
            },
        )

        # Get existing models for comparison
        existing_models = {
            model.name: model
            for model in self.env["llm.model"].search([("provider_id", "=", self.id)])
        }

        # Fetch models from provider
        model_to_fetch = self._context.get("default_model_to_fetch")
        if model_to_fetch:
            models_data = self.list_models(model_id=model_to_fetch)
        else:
            models_data = self.list_models()

        # Track models to prevent duplicates
        wizard_models = set()
        lines_to_create = []

        for model_data in models_data:
            details = model_data.get("details", {})
            name = model_data.get("name") or details.get("id")

            if not name:
                continue

            # Skip duplicates
            if name in wizard_models:
                continue
            wizard_models.add(name)

            # Determine model use and capabilities
            capabilities = details.get("capabilities", ["chat"])
            model_use = self._determine_model_use(name, capabilities)

            # Check against existing models
            existing = existing_models.get(name)
            status = "new"
            if existing:
                status = "modified" if existing.details != details else "existing"

            lines_to_create.append(
                {
                    "wizard_id": wizard.id,
                    "name": name,
                    "model_use": model_use,
                    "status": status,
                    "details": details,
                    "existing_model_id": existing.id if existing else False,
                    "selected": status in ["new", "modified"],
                },
            )

        # Create all lines
        if lines_to_create:
            self.env["llm.fetch.models.line"].create(lines_to_create)

        # Return action to open the wizard
        return {
            "type": "ir.actions.act_window",
            "res_model": "llm.fetch.models.wizard",
            "res_id": wizard.id,
            "view_mode": "form",
            "target": "new",
            "name": _("Import Models"),
        }

    def _determine_model_use(self, name, capabilities):
        """
        Determine the primary model use based on capabilities.

        This method classifies models into Odoo's model_use categories based on their
        capabilities. The classification follows a priority order from most specialized
        to most general.

        EXTENSION POINT: Override this method in your provider class to add custom
        model types or modify classification logic.

        Args:
            name (str): Model name/ID from the provider
            capabilities (list): List of capability strings (usually from API response)

        Returns:
            str: One of the model_use values from _get_available_model_usages()
                 Default options: "chat", "embedding", "multimodal", "completion", etc.

        Priority Order:
            1. transcription - Speech-to-text models
            2. embedding - Specialized embedding models
            3. multimodal - Models with vision/image understanding
            4. chat - General conversational models (default)

        Standard Capability Names:
            - "chat": Text-based conversations
            - "embedding"/"text-embedding": Vector embeddings
            - "multimodal"/"vision": Image/vision understanding
            - "transcription"/"speech_to_text"/"stt": Speech to text
            - "completion": Text completion
            - "function_calling": Tool/function support
            Provider-specific: "ocr", "image_generation", etc.

        Example Override:
            ```python
            class MyProvider(models.Model):
                _inherit = "llm.provider"

                def _determine_model_use(self, name, capabilities):
                    # Add custom model type
                    if "ocr" in capabilities:
                        return "ocr"
                    # Fall back to parent logic for standard types
                    return super()._determine_model_use(name, capabilities)
            ```

        See Also:
            - llm_mistral.models.mistral_provider for a working example
            - _<provider>_parse_model() for setting capabilities
        """
        # Priority 1: Speech-to-text models (specialized, distinct use case)
        if any(
            cap in capabilities for cap in ["transcription", "speech_to_text", "stt"]
        ):
            return "transcription"

        # Priority 2: Embedding models (specialized, distinct use case)
        if (
            any(cap in capabilities for cap in ["embedding", "text-embedding"])
            or "embedding" in name.lower()
        ):
            return "embedding"

        # Priority 3: Multimodal models (advanced capability)
        if any(cap in capabilities for cap in ["multimodal", "vision"]):
            return "multimodal"

        # Priority 4: Chat models (default for most LLMs)
        return "chat"

    def get_model(self, model=None, model_use="chat"):
        """Get a model to use for the given purpose

        Args:
            model: Optional specific model to use
            model_use: Type of model to get if no specific model provided

        Returns:
            llm.model record to use
        """
        if model:
            return model

        # Get models from provider
        models = self.model_ids

        # Filter for default model of requested type
        default_models = models.filtered(
            lambda m: m.default and m.model_use == model_use,
        )

        if not default_models:
            # Fallback to any model of requested type
            default_models = models.filtered(lambda m: m.model_use == model_use)

        if not default_models:
            raise ValueError(f"No {model_use} model found for provider {self.name}")

        return default_models[0]

    @staticmethod
    def serialize_datetime(obj):
        """Helper function to serialize datetime objects to ISO format strings."""
        if isinstance(obj, datetime):
            return obj.isoformat()
        return obj

    @staticmethod
    def serialize_model_data(data: dict) -> dict:
        """
        Recursively process dictionary to serialize datetime objects
        and handle any other non-serializable types.

        Args:
            data (dict): Dictionary potentially containing datetime objects

        Returns:
            dict: Processed dictionary with datetime objects converted to ISO strings
        """
        return {
            key: LLMProvider.serialize_datetime(value)
            if isinstance(value, datetime)
            else LLMProvider.serialize_model_data(value)
            if isinstance(value, dict)
            else [
                LLMProvider.serialize_model_data(item)
                if isinstance(item, dict)
                else LLMProvider.serialize_datetime(item)
                for item in value
            ]
            if isinstance(value, list)
            else value
            for key, value in data.items()
        }

    def format_tools(self, tools):
        """Format tools for the specific provider"""
        return self._dispatch("format_tools", tools)

    def format_messages(self, messages, system_prompt=None, model=None):
        """Format messages for this provider

        Args:
            messages: List of messages to format for specific provider, could be mail.message record set or similar data format
            system_prompt: Optional system prompt to include at the beginning of the messages
            model: llm.model record (to determine if multimodal)

        Returns:
            List of formatted messages in provider-specific format
        """
        return self._dispatch(
            "format_messages",
            messages,
            system_prompt=system_prompt,
            model=model,
        )

    def _get_provider_tool_params(self, tools, kwargs):
        """Hook for provider-specific tool parameters."""
        return {}
