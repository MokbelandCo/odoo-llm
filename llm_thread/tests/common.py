from unittest.mock import patch

DUMMY_SERVICE = "dummy"


def _dummy_chat(self, messages, model=None, stream=False, tools=None, prepend_messages=None, **kwargs):
    text = messages[-1:]._llm_context_text().strip() if messages else ""
    reply = f"Dummy reply: {text}"
    if stream:
        for index in range(0, len(reply), 16):
            yield {"content": reply[index : index + 16]}
        return
    yield {"role": "assistant", "content": reply}


def patch_dummy_provider(test, cleanup=None):
    """Give the test a ``dummy`` provider service that answers without a network.

    ``llm_dummy`` provides the same service. It is a local testing module, so
    most databases do not have it. In ``setUpClass``, pass the class and its
    ``addClassCleanup`` as ``cleanup``.
    """
    Provider = test.env["llm.provider"]
    if DUMMY_SERVICE in dict(Provider._get_available_services()):
        return
    provider_class = type(Provider)
    original = provider_class._get_available_services
    methods = {
        "_get_available_services": lambda self: original(self) + [(DUMMY_SERVICE, "Dummy")],
        "dummy_chat": _dummy_chat,
        "dummy_get_client": lambda self: None,
        "dummy_normalize_prepend_messages": lambda self, prepend_messages: prepend_messages or [],
        "dummy_format_tools": lambda self, tools: [],
        "dummy_format_messages": lambda self, messages, system_prompt=None, model=None: [],
    }
    for name, method in methods.items():
        patcher = patch.object(provider_class, name, method, create=True)
        patcher.start()
        (cleanup or test.addCleanup)(patcher.stop)
