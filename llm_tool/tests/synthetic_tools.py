"""Register synthetic ``@llm_tool`` methods for tests.

The method is decorated with the real decorator and its ``llm.tool`` record is
built from the decorator metadata, so a test call goes through argument
validation, execution and every installed wrapper.
"""

from unittest.mock import patch

SYNTHETIC_MODEL = "llm.tool"
# Put it in any value an error text must not repeat.
SECRET = "SYNTHETIC-SECRET-4111"


class Unsupported:
    """Not JSON-safe; its repr and str carry content that must not leak."""

    def __repr__(self):
        return f"<Unsupported {SECRET}>"

    __str__ = __repr__


def register_tool(test, method, **values):
    """Return the ``llm.tool`` record of ``method``, decorated with ``@llm_tool``."""
    Tool = test.env[SYNTHETIC_MODEL]
    name = method.__name__
    patcher = patch.object(type(Tool), name, method, create=True)
    patcher.start()
    test.addCleanup(patcher.stop)
    return Tool.create(
        {**Tool._extract_tool_values(SYNTHETIC_MODEL, name, method), **values}
    )


def tool_call(name, arguments="{}", call_id="call_synthetic"):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }
