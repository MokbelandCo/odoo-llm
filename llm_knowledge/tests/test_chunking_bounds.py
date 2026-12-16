from unittest.mock import patch

import tiktoken

from odoo.tests import TransactionCase, tagged


OPENAI_EMBEDDING_TOKEN_LIMIT = 8192
_CL100K = tiktoken.get_encoding("cl100k_base")


def _count_cl100k_tokens(text):
    return len(_CL100K.encode(text or "", disallowed_special=()))


def _deterministic_vector(text, dim=8):
    seed = sum((idx + 1) * ord(ch) for idx, ch in enumerate(text or "x"))
    vec = [float(((seed + (i * 31)) % 97) + 1) / 100.0 for i in range(dim)]
    norm = sum(x * x for x in vec) ** 0.5
    return [x / norm for x in vec]


def _make_strict_openai_embedding_stub(
    recorded_inputs, max_tokens=OPENAI_EMBEDDING_TOKEN_LIMIT, dim=8
):
    """Stub resembling OpenAI text-embedding-3-small: rejects empty & >max_tokens inputs."""

    def _stub(self, texts, model=None):
        if isinstance(texts, str):
            batch = [texts]
        else:
            batch = list(texts)
        for idx, item in enumerate(batch):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"Error code: 400 - Invalid 'input[{idx}]': input cannot be an empty string."
                )
            tok_count = _count_cl100k_tokens(item)
            if tok_count > max_tokens:
                raise ValueError(
                    f"Error code: 400 - Invalid 'input[{idx}]': maximum input length is {max_tokens} tokens (got {tok_count})."
                )
        recorded_inputs.extend(batch)
        return [_deterministic_vector(item, dim=dim) for item in batch]

    return _stub


@tagged("llm_knowledge", "post_install", "-at_install")
class TestChunkingBounds(TransactionCase):
    """Red-to-green tests for MH-1866 empty/oversized chunk prevention."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = cls.env["llm.provider"].create(
            {
                "name": "MH-1866 OpenAI Test Provider",
                "service": "openai",
                "api_key": "test-key",
            }
        )
        cls.embedding_model = cls.env["llm.model"].create(
            {
                "name": "text-embedding-3-small",
                "provider_id": cls.provider.id,
                "model_use": "embedding",
            }
        )
        cls.store = cls.env["llm.store"].create(
            {
                "name": "MH-1866 PGVector Test Store",
                "service": "pgvector",
                "pgvector_index_method": "ivfflat",
            }
        )
        cls.collection = cls.env["llm.knowledge.collection"].create(
            {
                "name": "MH-1866 Chunking Test Collection",
                "store_id": cls.store.id,
                "embedding_model_id": cls.embedding_model.id,
                "default_chunk_size": 200,
                "default_chunk_overlap": 20,
            }
        )
        cls.partner_model_id = cls.env["ir.model"]._get_id("res.partner")

    def _create_parsed_resource(
        self, name, content, target_chunk_size=200, target_chunk_overlap=20
    ):
        partner = self.env["res.partner"].create({"name": f"Partner {name}"})
        return self.env["llm.resource"].create(
            {
                "name": name,
                "model_id": self.partner_model_id,
                "res_id": partner.id,
                "state": "parsed",
                "content": content,
                "chunker": "default",
                "target_chunk_size": target_chunk_size,
                "target_chunk_overlap": target_chunk_overlap,
                "collection_ids": [(6, 0, [self.collection.id])],
            }
        )

    def test_trailing_punctuation_and_whitespace_never_create_empty_chunks(self):
        """Reproduce MH-1866 empty trailing chunk bug (chunks 16272 / 2100)."""
        # Exact pattern that caused _chunk_default() to emit an empty trailing chunk:
        # sentence > target_chunk_size ending in '.' followed by trailing whitespace.
        long_sentence = ("word " * 260).strip() + ".\n   \t  "
        resource = self._create_parsed_resource(
            "Trailing Punctuation Empty Chunk Repro",
            long_sentence,
            target_chunk_size=200,
            target_chunk_overlap=20,
        )

        resource.chunk()
        chunks = resource.chunk_ids
        self.assertTrue(chunks, "Nonempty resource should produce at least one chunk")
        for chunk in chunks:
            self.assertTrue(
                chunk.content and chunk.content.strip(),
                f"Chunk {chunk.id} (seq={chunk.sequence}) must not be empty/whitespace-only",
            )

        recorded = []
        with patch.object(
            type(self.env["llm.provider"]),
            "openai_embedding",
            _make_strict_openai_embedding_stub(recorded),
        ):
            result = self.collection.embed_resources(
                specific_resource_ids=[resource.id]
            )

        self.assertTrue(result and result.get("success"))
        self.assertEqual(resource.state, "ready")
        self.assertTrue(recorded)
        for item in recorded:
            self.assertTrue(item.strip())

    def test_markup_producing_empty_text_handled_without_empty_chunk_or_ready(self):
        """HTML/markup yielding only whitespace must produce 0 chunks and never stay chunked or ready."""
        partner = self.env["res.partner"].create({"name": "Empty Markup Partner"})
        resource = self.env["llm.resource"].create(
            {
                "name": "Empty HTML Resource",
                "model_id": self.partner_model_id,
                "res_id": partner.id,
                "state": "retrieved",
                "parser": "default",
                "chunker": "default",
                "collection_ids": [(6, 0, [self.collection.id])],
            }
        )
        # Parse HTML that converts to whitespace-only text
        resource._parse_html(
            partner,
            {
                "field_name": "description",
                "mimetype": "text/html",
                "rawcontent": "<div><p>   &nbsp;  <br/> </p><span>\n\t</span></div>",
            },
        )
        resource.write({"state": "parsed"})

        resource.chunk()
        self.assertEqual(
            len(resource.chunk_ids),
            0,
            "Genuinely contentless markup must not create empty chunks",
        )
        self.assertNotEqual(
            resource.state,
            "chunked",
            "Contentless resource must not remain stuck in chunked state",
        )
        self.assertNotEqual(
            resource.state,
            "ready",
            "Contentless resource must not falsely claim ready state",
        )

    def test_oversized_unbroken_base64_and_url_list_split_within_token_limit(self):
        """Reproduce MH-1866 oversized chunks (chunks 8879 base64 & 15351 URL footnotes)."""
        # Case 1: long unbroken base64-like payload (~12,000+ cl100k_base tokens)
        unbroken_body = (
            "START_MARKER_OMA_ISSUE "
            + ("A1b2C3d4E5f6G7h8I9j0+/=" * 950)
            + " END_MARKER_OMA_RESOLVED"
        )
        self.assertGreater(
            _count_cl100k_tokens(unbroken_body),
            OPENAI_EMBEDDING_TOKEN_LIMIT,
            "Fixture must exceed 8192 cl100k_base tokens",
        )
        res_unbroken = self._create_parsed_resource(
            "Oversized Unbroken Base64 Repro",
            unbroken_body,
            target_chunk_size=200,
            target_chunk_overlap=20,
        )

        # Case 2: large URL footnote list with no sentence-ending '. ' breaks
        url_lines = [
            f"[{idx}] https://github.com/MokbelandCo/mokbelhealth_docker/blob/9b6fda0802d6f592f827526078101337f8070006/module_{idx}/LICENSE"
            for idx in range(1, 360)
        ]
        url_content = (
            "BEGIN_DEPENDENCY_INVENTORY\n"
            + "\n".join(url_lines)
            + "\nFINAL_DEPENDENCY_MARKER"
        )
        self.assertGreater(
            _count_cl100k_tokens(url_content),
            OPENAI_EMBEDDING_TOKEN_LIMIT,
            "URL fixture must exceed 8192 cl100k_base tokens",
        )
        res_urls = self._create_parsed_resource(
            "Oversized URL List Repro",
            url_content,
            target_chunk_size=200,
            target_chunk_overlap=20,
        )

        (res_unbroken | res_urls).chunk()

        for res, start_marker, end_marker in [
            (res_unbroken, "START_MARKER_OMA_ISSUE", "END_MARKER_OMA_RESOLVED"),
            (res_urls, "BEGIN_DEPENDENCY_INVENTORY", "FINAL_DEPENDENCY_MARKER"),
        ]:
            chunks = res.chunk_ids.sorted("sequence")
            self.assertGreater(len(chunks), 1, f"{res.name} should split into multiple chunks")
            for chunk in chunks:
                self.assertTrue(chunk.content and chunk.content.strip())
                tok_count = _count_cl100k_tokens(chunk.content)
                self.assertLessEqual(
                    tok_count,
                    OPENAI_EMBEDDING_TOKEN_LIMIT,
                    f"Chunk {chunk.sequence} of {res.name} exceeded 8192 tokens ({tok_count})",
                )
            combined = "\n".join(chunks.mapped("content"))
            self.assertIn(start_marker, combined)
            self.assertIn(end_marker, combined)

        recorded = []
        with patch.object(
            type(self.env["llm.provider"]),
            "openai_embedding",
            _make_strict_openai_embedding_stub(recorded),
        ):
            result = self.collection.embed_resources(
                specific_resource_ids=[res_unbroken.id, res_urls.id]
            )

        self.assertTrue(result and result.get("success"))
        self.assertEqual(res_unbroken.state, "ready")
        self.assertEqual(res_urls.state, "ready")
        self.assertTrue(recorded)

    def test_oversized_code_xml_table_and_unicode_with_overlap_deterministic(self):
        """XML/code, Markdown tables, and Unicode split deterministically within bounds."""
        table_rows = [
            f"| row_{i} | `<field name=\"subtask_{i}\" widget=\"timesheet_uom\"/>` | 患者データ-{i}-🧪 |"
            for i in range(1, 260)
        ]
        content = (
            "XML_TABLE_START\n"
            "| Key | Snippet | Unicode |\n"
            "| --- | --- | --- |\n"
            + "\n".join(table_rows)
            + "\nXML_TABLE_END"
        )
        self.assertGreater(_count_cl100k_tokens(content), OPENAI_EMBEDDING_TOKEN_LIMIT)

        res = self._create_parsed_resource(
            "Oversized XML Table Unicode Repro",
            content,
            target_chunk_size=300,
            target_chunk_overlap=30,
        )
        res.chunk()
        first_run = list(res.chunk_ids.sorted("sequence").mapped("content"))
        self.assertGreater(len(first_run), 1)
        for text in first_run:
            self.assertTrue(text and text.strip())
            self.assertLessEqual(_count_cl100k_tokens(text), 300)
        self.assertIn("XML_TABLE_START", "\n".join(first_run))
        self.assertIn("XML_TABLE_END", "\n".join(first_run))
        self.assertIn("患者データ-125-🧪", "\n".join(first_run))

        # Re-chunking the exact same content must be deterministic
        res.write({"state": "parsed"})
        res.chunk()
        second_run = list(res.chunk_ids.sorted("sequence").mapped("content"))
        self.assertEqual(first_run, second_run)

    def test_target_chunk_size_clamped_to_embedding_model_limit(self):
        """Even if target_chunk_size > model limit, emitted chunks must stay <= model limit."""
        text = (
            "CLAMP_START "
            + " ".join(f"token_item_{i:04d}" for i in range(3000))
            + " CLAMP_END"
        )
        self.assertGreater(_count_cl100k_tokens(text), OPENAI_EMBEDDING_TOKEN_LIMIT)

        res = self._create_parsed_resource(
            "Large Target Size Clamp Test",
            text,
            target_chunk_size=12000,
            target_chunk_overlap=100,
        )
        res.chunk()

        chunks = res.chunk_ids.sorted("sequence")
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(
                _count_cl100k_tokens(chunk.content),
                OPENAI_EMBEDDING_TOKEN_LIMIT,
            )

        recorded = []
        with patch.object(
            type(self.env["llm.provider"]),
            "openai_embedding",
            _make_strict_openai_embedding_stub(recorded),
        ):
            result = self.collection.embed_resources(specific_resource_ids=[res.id])
        self.assertTrue(result and result.get("success"))
        self.assertEqual(res.state, "ready")
