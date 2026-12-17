from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.llm_mcp.models.llm_mcp_http_client import MCPHttpClient


@tagged("post_install", "-at_install", "llm_mcp", "mh_1888")
class TestLLMMCPHttpPayloadParse(TransactionCase):
    """MH-1888 / MH-1890: safe structuredContent, JSON, and bounded legacy Python-literal parsing."""

    def _make_client(self):
        server = self.env["llm.mcp.server"].sudo().create(
            {
                "name": "HTTP Parse Unit Server",
                "transport": "http",
                "url": "https://mcp-parse-test.example.invalid/mcp",
                "is_active": True,
            }
        )
        client = MCPHttpClient(self.env, server)
        client.state.initialized = True
        return client

    def test_parse_mcp_text_payload_json_and_legacy_literal_and_safety(self):
        from odoo.addons.llm_mcp.models.llm_mcp_http_client import (
            MAX_MCP_TEXT_PARSE_BYTES,
            _parse_mcp_text_payload,
        )

        # Standard JSON dict and list
        self.assertEqual(_parse_mcp_text_payload('{"results": [1, 2]}'), {"results": [1, 2]})
        self.assertEqual(_parse_mcp_text_payload('[1, "two"]'), [1, "two"])

        # Legacy Python str(dict) / str(list) literal
        self.assertEqual(
            _parse_mcp_text_payload("{'results': [{'title': 'NAVIS-EX', 'active': True, 'none': None}]}"),
            {"results": [{"title": "NAVIS-EX", "active": True, "none": None}]},
        )
        self.assertEqual(_parse_mcp_text_payload("[{'id': 1}]"), [{"id": 1}])

        # Malicious code expression must NEVER be eval'd; falls back to raw text dict
        malicious = "__import__('os').system('echo pwned')"
        self.assertEqual(_parse_mcp_text_payload(malicious), {"result": malicious})
        wrapped_malicious = "{'x': __import__('os').system('echo pwned')}"
        self.assertEqual(_parse_mcp_text_payload(wrapped_malicious), {"result": wrapped_malicious})

        # Oversized payload (> 512 KiB) must not be parsed; falls back safely
        oversized = "{'big': '" + ("a" * (MAX_MCP_TEXT_PARSE_BYTES + 16)) + "'}"
        self.assertEqual(_parse_mcp_text_payload(oversized), {"result": oversized})

        # Plain text, empty string, non-str, and unsupported literal tuple fall back safely
        self.assertEqual(_parse_mcp_text_payload("plain text response"), {"result": "plain text response"})
        self.assertEqual(_parse_mcp_text_payload("   "), {"result": "   "})
        self.assertEqual(_parse_mcp_text_payload(None), {"result": None})
        self.assertEqual(_parse_mcp_text_payload("(1, 2, 3)"), {"result": "(1, 2, 3)"})

    def test_call_tool_prefers_structured_content_and_parses_legacy_text(self):
        client = self._make_client()

        # 1. structuredContent takes precedence over text content
        with patch.object(
            client,
            "_post",
            return_value={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "structuredContent": {"results": [{"id": 42, "source": "structured"}]},
                    "content": [{"type": "text", "text": '{"results": [{"id": 99}]}'}],
                },
            },
        ):
            self.assertEqual(
                client.call_tool("knowledge_retriever", {"query": "test"}),
                {"results": [{"id": 42, "source": "structured"}]},
            )

        # 2. Legacy Python dict literal in text content is parsed safely
        with patch.object(
            client,
            "_post",
            return_value={
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "content": [{"type": "text", "text": "{'collection_id': 77, 'results': [{'id': 501}]}"}],
                },
            },
        ):
            self.assertEqual(
                client.call_tool("knowledge_retriever", {"query": "NAVIS-EX"}),
                {"collection_id": 77, "results": [{"id": 501}]},
            )

        # 3. isError response preserves existing error contract
        with patch.object(
            client,
            "_post",
            return_value={
                "jsonrpc": "2.0",
                "id": 3,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "permission denied"}],
                },
            },
        ):
            self.assertEqual(
                client.call_tool("knowledge_retriever", {"query": "secret"}),
                {"error": "permission denied"},
            )
