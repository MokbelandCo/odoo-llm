"""Provider-agnostic embedding token counting, limit helpers, and error classification."""

import logging
import math
import re
from functools import lru_cache

from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Conservative defaults when neither model metadata nor provider registry defines limits.
DEFAULT_FALLBACK_MAX_INPUT_TOKENS = 8192
DEFAULT_FALLBACK_SAFE_INPUT_TOKENS = 4096
DEFAULT_FALLBACK_MAX_BATCH_SIZE = 2048
DEFAULT_FALLBACK_MAX_BATCH_TOKENS = None

# Invisible/zero-width characters that contribute no searchable meaning by themselves.
_INVISIBLE_ONLY_RE = re.compile(r"[\s\u200b-\u200d\u2060\ufeff]+")

try:
    import tiktoken
except ImportError:  # pragma: no cover - optional in minimal installs
    tiktoken = None


class LLMEmbeddingError(UserError):
    """Structured, non-sensitive embedding error distinguishing invalid input from transient failures."""

    def __init__(
        self,
        message,
        *,
        error_class="provider_error",
        retryable=False,
        model_name=None,
        details=None,
    ):
        super().__init__(message)
        self.error_class = error_class
        self.retryable = bool(retryable)
        self.model_name = model_name
        self.details = dict(details or {})


def has_meaningful_text(text):
    """Return True iff ``text`` is a string containing non-whitespace meaningful characters."""
    if not isinstance(text, str) or not text:
        return False
    return bool(_INVISIBLE_ONLY_RE.sub("", text))


def conservative_token_count(text):
    """Documented conservative upper-bound token estimate when no exact tokenizer is available.

    Uses UTF-8 byte length scaled by 3/4 (ceil(bytes * 0.75)) with a minimum of 1
    for any nonempty string. This avoids underestimating dense ASCII (base64, hex,
    XML, URLs ~1.4-2.0 chars/token) and multi-byte Unicode (CJK/emoji ~1-2 tokens/char).
    """
    if not isinstance(text, str) or not text:
        return 0
    byte_len = len(text.encode("utf-8"))
    return max(1, math.ceil(byte_len * 0.75))


@lru_cache(maxsize=32)
def get_tiktoken_encoding(encoding_name=None, model_name=None):
    """Return a cached tiktoken Encoding or None if unavailable."""
    if tiktoken is None:
        return None
    if encoding_name:
        try:
            return tiktoken.get_encoding(encoding_name)
        except Exception as exc:  # noqa: BLE001 - graceful offline/missing-encoding fallback
            _logger.debug("tiktoken encoding %r unavailable: %s", encoding_name, exc)
    if model_name:
        try:
            return tiktoken.encoding_for_model(model_name)
        except Exception as exc:  # noqa: BLE001 - unknown model falls back cleanly
            _logger.debug("tiktoken model encoding for %r unavailable: %s", model_name, exc)
    return None


def get_tokenizer_pair(encoding_name=None, model_name=None):
    """Return ``(encode_fn, decode_fn)`` backed by tiktoken, or ``(None, None)``."""
    enc = get_tiktoken_encoding(encoding_name=encoding_name, model_name=model_name)
    if enc is None:
        return None, None
    return (
        lambda text: enc.encode(text, disallowed_special=()),
        lambda token_ids: enc.decode(token_ids),
    )


def count_tokens_for_model(text, model_name=None, tokenizer_name=None):
    """Count tokens using the model's tokenizer when available, else conservative fallback."""
    if not isinstance(text, str) or not text:
        return 0
    enc = get_tiktoken_encoding(encoding_name=tokenizer_name, model_name=model_name)
    if enc is not None:
        return len(enc.encode(text, disallowed_special=()))
    return conservative_token_count(text)


def classify_embedding_exception(exc):
    """Classify an embedding exception into ``(error_class, retryable)``.

    Distinguishes permanent invalid inputs and limit violations from transient
    throttling/network/5xx errors so repair loops never retry permanently invalid
    inputs forever while preserving retryability for transient failures.
    """
    if isinstance(exc, LLMEmbeddingError):
        return exc.error_class, exc.retryable

    status = getattr(exc, "status_code", None)
    text = str(exc or "").lower()
    exc_name = type(exc).__name__.lower()

    if status in (401, 403) or "authentication" in exc_name or "api key" in text:
        return "authentication", False
    if status == 429 or "ratelimit" in exc_name or "rate limit" in text:
        return "rate_limit", True
    if (
        (status is not None and status >= 500)
        or "timeout" in exc_name
        or "connection" in exc_name
        or "temporarily unavailable" in text
        or "service unavailable" in text
    ):
        return "transient", True
    if (
        "maximum input length" in text
        or "maximum context length" in text
        or "too many tokens" in text
        or "exceeds the maximum" in text
        or "token limit" in text
    ):
        return "input_too_long", False
    if (
        "cannot be an empty string" in text
        or "empty input" in text
        or "invalid 'input" in text
        or status == 400
    ):
        return "invalid_input", False
    return "provider_error", True
