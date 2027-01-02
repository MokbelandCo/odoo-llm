"""The one JSON contract for tool results.

``llm.tool.execute()`` passes every return value through
``normalize_tool_result``, so the chat, background runs, approvals and the MCP
server read the same data. Tool code returns Python data and does not
serialize it.

Accepted values: ``None``, ``bool``, ``int``, finite ``float``, ``str``,
``list``, ``tuple``, ``dict``, ``date`` and ``datetime``. Anything else raises
``ToolResultError``. Add a type here, with tests, only when every surface
should read it the same way.
"""

import math
import re
from datetime import date

import psycopg2

MAX_DEPTH = 100
MAX_PATH_PARTS = 6
MAX_TYPE_NAME = 60
MAX_ERROR_TEXT = 4000

# Only names that look like schema fields are shown; other keys may be data.
_FIELD_NAME = re.compile(r"[a-z_]{1,40}")
# PostgreSQL jsonb cannot store these, although Python's json module accepts them.
_UNSTORABLE_TEXT = re.compile("[\x00\ud800-\udfff]")


class ToolResultError(ValueError):
    """A tool returned data that is not valid JSON.

    The text names types and schema fields only, never a value, so it is safe
    to log, store and send to a model or MCP client.
    """


def normalize_tool_result(value):
    """Return ``value`` as plain JSON data, or raise ``ToolResultError``.

    Dates become ISO 8601 text. A ``date`` stays a date, and a ``datetime``
    gets no offset that it did not already have. ``value`` is not modified.
    """
    return _normalize(value, (), set())


def tool_error_text(error):
    """Return bounded text for ``error`` that can be stored and shown.

    A tool's own message is kept. A database error can quote row data, so only
    its kind, constraint and column are reported.
    """
    if isinstance(error, psycopg2.Error):
        details = [type_name(error)]
        if error.diag.constraint_name:
            details.append(f"constraint {error.diag.constraint_name}")
        if error.diag.column_name:
            details.append(f"column {error.diag.column_name}")
        return f"The database refused the operation ({', '.join(details)})."
    text = _UNSTORABLE_TEXT.sub("?", str(error))
    if len(text) > MAX_ERROR_TEXT:
        text = text[: MAX_ERROR_TEXT - 1] + "\u2026"
    return text


def type_name(value):
    return type(value).__name__[:MAX_TYPE_NAME]


def _normalize(value, path, ancestors):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if _UNSTORABLE_TEXT.search(value):
            raise _error("text has a NUL or an unpaired surrogate character", path)
        return str.__str__(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _error("number is not finite", path)
        return float(value)
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, (dict, list, tuple)):
        raise _error(f"type {type_name(value)} is not supported", path)

    if id(value) in ancestors:
        raise _error("data refers to itself", path)
    if len(path) >= MAX_DEPTH:
        raise _error(f"data is nested more than {MAX_DEPTH} levels", path)
    ancestors.add(id(value))
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = _normalize_key(key, path)
            if name in result:
                raise _error("two keys have the same text", path)
            result[name] = _normalize(item, (*path, name), ancestors)
    else:
        result = [
            _normalize(item, (*path, index), ancestors)
            for index, item in enumerate(value)
        ]
    ancestors.discard(id(value))
    return result


def _normalize_key(key, path):
    """Keys are text. An integer, such as a record id, becomes its digits."""
    if isinstance(key, int) and not isinstance(key, bool):
        return str(int(key))
    if not isinstance(key, str):
        raise _error(f"key type {type_name(key)} is not supported", path)
    return _normalize(key, path, set())


def _error(reason, path):
    label = ""
    for part in path[:MAX_PATH_PARTS]:
        if isinstance(part, int):
            label += f"[{part}]"
        else:
            label += f".{part if _FIELD_NAME.fullmatch(part) else '?'}"
    if len(path) > MAX_PATH_PARTS:
        label += "\u2026"
    where = f" at {label.lstrip('.')}" if label else ""
    return ToolResultError(f"The tool result is not valid JSON data: {reason}{where}.")
