from unittest.mock import patch

import tiktoken

from odoo.tests import TransactionCase, tagged


OPENAI_EMBEDDING_TOKEN_LIMIT = 8192
_CL100K = tiktoken.get_encoding("cl100k_base")


def _count_cl100k_tokens(text):
    return len(_CL100K.encode(text or "", disallowed_special=()))


def _semantic_marker_vector(text, dim=8):
    """Deterministic unit vector that aligns strongly with START/END retrieval markers."""
    lower = (text or "").lower()
    if "alpha_start_beacon" in lower:
        vec = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    elif "omega_end_beacon" in lower:
        vec = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    else:
        seed = sum((idx + 1) * ord(ch) for idx, ch in enumerate(lower or "fallback"))
        vec = [0.05, 0.05] + [
            float(((seed + (i * 31)) % 97) + 1) / 100.0 for i in range(dim - 2)
        ]
    norm = sum(x * x for x in vec) ** 0.5
    return [x / norm for x in vec]


def _make_strict_openai_embedding_stub(
    recorded_calls, max_tokens=OPENAI_EMBEDDING_TOKEN_LIMIT, dim=8
):
    def _stub(self, texts, model=None):
        batch = [texts] if isinstance(texts, str) else list(texts)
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
        recorded_calls.append(
            {
                "model": model.name if model else None,
                "count": len(batch),
                "texts": list(batch),
            }
        )
        return [_semantic_marker_vector(item, dim=dim) for item in batch]

    return _stub


@tagged("llm_pgvector", "post_install", "-at_install")
class TestPgVectorChunkRepair(TransactionCase):
    """PGVector-backed integration regressions for MH-1866 legacy malformed chunk repair."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = cls.env["llm.provider"].create(
            {
                "name": "MH-1866 Repair Test OpenAI Provider",
                "service": "openai",
                "api_key": "test-key",
            }
        )
        cls.embedding_model_a = cls.env["llm.model"].create(
            {
                "name": "text-embedding-3-small",
                "provider_id": cls.provider.id,
                "model_use": "embedding",
            }
        )
        cls.embedding_model_b = cls.env["llm.model"].create(
            {
                "name": "text-embedding-3-large",
                "provider_id": cls.provider.id,
                "model_use": "embedding",
            }
        )
        cls.store = cls.env["llm.store"].create(
            {
                "name": "MH-1866 Repair PGVector Store",
                "service": "pgvector",
                "pgvector_index_method": "ivfflat",
            }
        )
        cls.partner_model_id = cls.env["ir.model"]._get_id("res.partner")

    def _create_resource_with_chunks(
        self, name, collections, chunk_texts, state="chunked", content=""
    ):
        partner = self.env["res.partner"].create({"name": f"Partner {name}"})
        resource = self.env["llm.resource"].create(
            {
                "name": name,
                "model_id": self.partner_model_id,
                "res_id": partner.id,
                "state": state,
                "content": content,
                "target_chunk_size": 200,
                "target_chunk_overlap": 20,
                "collection_ids": [(6, 0, collections.ids)],
            }
        )
        chunks = self.env["llm.knowledge.chunk"]
        for seq, text in enumerate(chunk_texts, start=1):
            # Seed with placeholder first so even if ORM adds non-empty constraints,
            # we can inject legacy malformed empty chunks via raw SQL below.
            placeholder = text if text and text.strip() else "__LEGACY_EMPTY_SEED__"
            chunk = self.env["llm.knowledge.chunk"].create(
                {
                    "resource_id": resource.id,
                    "sequence": seq,
                    "content": placeholder,
                }
            )
            if placeholder == "__LEGACY_EMPTY_SEED__":
                chunk.flush_recordset(["content"])
                self.env.cr.execute(
                    "UPDATE llm_knowledge_chunk SET content = %s WHERE id = %s",
                    (text, chunk.id),
                )
                chunk.invalidate_recordset(["content"])
            chunks |= chunk
        return resource, chunks

    def _raw_embedding_row_id(self, chunk_id, model_id):
        self.env["llm.knowledge.chunk.embedding"].flush_model()
        self.env.cr.execute(
            """
            SELECT id
            FROM llm_knowledge_chunk_embedding
            WHERE chunk_id = %s
              AND embedding_model_id = %s
              AND embedding IS NOT NULL
            """,
            (chunk_id, model_id),
        )
        row = self.env.cr.fetchone()
        return row[0] if row else None

    def test_preflight_and_repair_legacy_empty_and_oversized_chunks_idempotent(self):
        """Audit, dry-run, repair legacy empty/oversized chunks, verify idempotency and retrieval."""
        collection = self.env["llm.knowledge.collection"].create(
            {
                "name": "MH-1866 Legacy Repair Collection",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
                "default_chunk_size": 200,
                "default_chunk_overlap": 20,
            }
        )

        # Resource A: already healthy and ready (vectors must remain untouched)
        res_good, chunks_good = self._create_resource_with_chunks(
            "Healthy Ready Resource",
            collection,
            ["Healthy chunk one.", "Healthy chunk two."],
            state="ready",
            content="Healthy chunk one. Healthy chunk two.",
        )
        collection.insert_vectors(
            vectors=[_semantic_marker_vector(c.content) for c in chunks_good],
            ids=chunks_good.ids,
        )
        good_row_ids_before = {
            c.id: self._raw_embedding_row_id(c.id, self.embedding_model_a.id)
            for c in chunks_good
        }

        # Resource B: 1 valid embedded chunk + 1 legacy empty chunk (like chunks 16272 / 2100)
        res_empty_tail, chunks_b = self._create_resource_with_chunks(
            "Legacy Empty Tail Chunk Resource",
            collection,
            ["Valid task description chunk.", ""],
            state="chunked",
            content="Valid task description chunk.",
        )
        valid_b = chunks_b[0]
        empty_b = chunks_b[1]
        collection.insert_vectors(
            vectors=[_semantic_marker_vector(valid_b.content)],
            ids=[valid_b.id],
        )
        valid_b_emb_before = self._raw_embedding_row_id(
            valid_b.id, self.embedding_model_a.id
        )

        # Resource C: 1 valid embedded chunk + 1 legacy oversized chunk (>8192 cl100k_base tokens)
        oversized_text = (
            "ALPHA_START_BEACON intro section\n"
            + "\n".join(
                f"[{i}] https://github.com/MokbelandCo/mokbelhealth_docker/blob/9b6fda0802d6f592f827526078101337f8070006/pkg_{i}/LICENSE"
                for i in range(1, 360)
            )
            + "\nOMEGA_END_BEACON concluding section"
        )
        self.assertGreater(
            _count_cl100k_tokens(oversized_text), OPENAI_EMBEDDING_TOKEN_LIMIT
        )
        res_oversized, chunks_c = self._create_resource_with_chunks(
            "Legacy Oversized Chunk Resource",
            collection,
            ["Summary header chunk.", oversized_text],
            state="chunked",
            content="Summary header chunk.\n\n" + oversized_text,
        )
        valid_c = chunks_c[0]
        oversized_c = chunks_c[1]
        collection.insert_vectors(
            vectors=[_semantic_marker_vector(valid_c.content)],
            ids=[valid_c.id],
        )
        valid_c_emb_before = self._raw_embedding_row_id(
            valid_c.id, self.embedding_model_a.id
        )

        # Resource D: genuinely contentless resource with only a legacy empty chunk
        res_contentless, chunks_d = self._create_resource_with_chunks(
            "Genuinely Contentless Resource",
            collection,
            ["   \n\t  "],
            state="chunked",
            content="   \n\t  ",
        )
        empty_d = chunks_d[0]

        # 1. Preflight audit detects empty and oversized chunks without mutating anything
        audit_before = collection.pgvector_audit_embeddings()
        self.assertGreaterEqual(audit_before["totals"].get("empty_chunks", 0), 2)
        self.assertGreaterEqual(audit_before["totals"].get("oversized_chunks", 0), 1)

        # 2. Dry-run makes zero DB changes and zero provider calls
        dry_calls = []
        with patch.object(
            type(self.env["llm.provider"]),
            "openai_embedding",
            _make_strict_openai_embedding_stub(dry_calls),
        ):
            dry_report = collection.pgvector_repair_embeddings(
                batch_size=10, max_chunks=250, dry_run=True, commit_batches=False
            )
        self.assertTrue(dry_report["dry_run"])
        self.assertEqual(len(dry_calls), 0)
        self.assertTrue(empty_b.exists())
        self.assertTrue(oversized_c.exists())
        self.assertTrue(empty_d.exists())

        # 3. Real bounded repair
        repair_calls = []
        with patch.object(
            type(self.env["llm.provider"]),
            "openai_embedding",
            _make_strict_openai_embedding_stub(repair_calls),
        ):
            report_1 = collection.pgvector_repair_embeddings(
                batch_size=25, max_chunks=250, dry_run=False, commit_batches=False
            )

        self.assertEqual(report_1["failed_pairs"], 0, f"Unexpected errors: {report_1['errors']}")
        self.assertEqual(report_1["remaining_pairs"], 0)
        self.assertEqual(report_1["remaining_false_ready_resources"], 0)
        self.assertGreaterEqual(report_1.get("empty_chunks_removed", 0), 2)
        self.assertGreaterEqual(report_1.get("oversized_chunks_repaired", 0), 1)

        # Existing valid chunks and their embedding rows must be completely preserved!
        for c in chunks_good:
            self.assertEqual(
                self._raw_embedding_row_id(c.id, self.embedding_model_a.id),
                good_row_ids_before[c.id],
                "Unrelated valid chunk embedding must not be re-embedded or replaced",
            )
        self.assertTrue(valid_b.exists())
        self.assertEqual(
            self._raw_embedding_row_id(valid_b.id, self.embedding_model_a.id),
            valid_b_emb_before,
        )
        self.assertFalse(empty_b.exists(), "Legacy empty chunk must be removed")

        self.assertTrue(valid_c.exists())
        self.assertEqual(
            self._raw_embedding_row_id(valid_c.id, self.embedding_model_a.id),
            valid_c_emb_before,
        )
        self.assertFalse(oversized_c.exists(), "Obsolete oversized chunk must be replaced")

        # States: eligible resources ready, genuinely contentless resource parsed (not chunked/ready)
        self.assertEqual(res_good.state, "ready")
        self.assertEqual(res_empty_tail.state, "ready")
        self.assertEqual(res_oversized.state, "ready")
        self.assertEqual(res_contentless.state, "parsed")
        self.assertEqual(len(res_contentless.chunk_ids), 0)

        # Semantic retrieval finds BOTH start and end of originally oversized chunk
        start_hits = collection.search_vectors(
            query_vector=_semantic_marker_vector("ALPHA_START_BEACON"),
            limit=5,
            min_similarity=0.8,
        )
        end_hits = collection.search_vectors(
            query_vector=_semantic_marker_vector("OMEGA_END_BEACON"),
            limit=5,
            min_similarity=0.8,
        )
        start_hit_res_ids = {
            self.env["llm.knowledge.chunk"].browse(h["id"]).resource_id.id
            for h in start_hits
        }
        end_hit_res_ids = {
            self.env["llm.knowledge.chunk"].browse(h["id"]).resource_id.id
            for h in end_hits
        }
        self.assertIn(res_oversized.id, start_hit_res_ids)
        self.assertIn(res_oversized.id, end_hit_res_ids)

        # 4. Second repair run must be strictly idempotent (zero provider calls, zero changes)
        rerun_calls = []
        with patch.object(
            type(self.env["llm.provider"]),
            "openai_embedding",
            _make_strict_openai_embedding_stub(rerun_calls),
        ):
            report_2 = collection.pgvector_repair_embeddings(
                batch_size=25, max_chunks=250, dry_run=False, commit_batches=False
            )
        self.assertEqual(len(rerun_calls), 0, "Idempotent rerun must make 0 provider calls")
        self.assertEqual(report_2["repaired_pairs"], 0)
        self.assertEqual(report_2["remaining_pairs"], 0)
        self.assertEqual(report_2.get("empty_chunks_removed", 0), 0)
        self.assertEqual(report_2.get("oversized_chunks_repaired", 0), 0)

    def test_repair_shared_resource_across_collections_and_models(self):
        """Replacing an oversized chunk on a shared resource repairs ALL required models."""
        col_a = self.env["llm.knowledge.collection"].create(
            {
                "name": "Shared Repair Col A",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        col_b = self.env["llm.knowledge.collection"].create(
            {
                "name": "Shared Repair Col B",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_b.id,
            }
        )
        oversized = "SHARED_START " + ("x1y2z3w4 " * 3200) + " SHARED_END"
        self.assertGreater(_count_cl100k_tokens(oversized), OPENAI_EMBEDDING_TOKEN_LIMIT)

        res_shared, chunks = self._create_resource_with_chunks(
            "Shared Oversized Resource",
            col_a | col_b,
            ["Shared valid chunk.", oversized],
            state="chunked",
            content="Shared valid chunk.\n\n" + oversized,
        )
        valid_chunk = chunks[0]
        # Valid chunk already embedded in both models
        col_a.insert_vectors(
            vectors=[_semantic_marker_vector(valid_chunk.content)],
            ids=[valid_chunk.id],
        )
        col_b.insert_vectors(
            vectors=[_semantic_marker_vector(valid_chunk.content)],
            ids=[valid_chunk.id],
        )
        valid_a_before = self._raw_embedding_row_id(
            valid_chunk.id, self.embedding_model_a.id
        )
        valid_b_before = self._raw_embedding_row_id(
            valid_chunk.id, self.embedding_model_b.id
        )

        calls = []
        with patch.object(
            type(self.env["llm.provider"]),
            "openai_embedding",
            _make_strict_openai_embedding_stub(calls),
        ):
            report = (col_a | col_b).pgvector_repair_embeddings(
                batch_size=50, max_chunks=500, dry_run=False, commit_batches=False
            )

        self.assertEqual(report["failed_pairs"], 0)
        self.assertEqual(report["remaining_pairs"], 0)
        self.assertEqual(res_shared.state, "ready")
        # Both models must have persisted vectors for EVERY chunk of res_shared
        for chunk in res_shared.chunk_ids:
            self.assertIsNotNone(
                self._raw_embedding_row_id(chunk.id, self.embedding_model_a.id)
            )
            self.assertIsNotNone(
                self._raw_embedding_row_id(chunk.id, self.embedding_model_b.id)
            )
        # Valid chunk's existing vectors in both models were preserved
        self.assertEqual(
            self._raw_embedding_row_id(valid_chunk.id, self.embedding_model_a.id),
            valid_a_before,
        )
        self.assertEqual(
            self._raw_embedding_row_id(valid_chunk.id, self.embedding_model_b.id),
            valid_b_before,
        )

    def test_repair_transient_failure_rollback_and_retry(self):
        """Transient provider failure leaves resource chunked; subsequent retry succeeds cleanly."""
        collection = self.env["llm.knowledge.collection"].create(
            {
                "name": "Transient Retry Repair Collection",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        oversized = "RETRY_START " + ("abc123def456 " * 2500) + " RETRY_END"
        self.assertGreater(_count_cl100k_tokens(oversized), OPENAI_EMBEDDING_TOKEN_LIMIT)
        res, _chunks = self._create_resource_with_chunks(
            "Transient Retry Resource",
            collection,
            [oversized],
            state="chunked",
            content=oversized,
        )

        # First attempt fails transiently with 429 during embedding
        def _transient_fail(self, texts, model=None):
            raise RuntimeError("Error code: 429 - Rate limit reached")

        with patch.object(
            type(self.env["llm.provider"]),
            "openai_embedding",
            _transient_fail,
        ):
            report_fail = collection.pgvector_repair_embeddings(
                batch_size=50, max_chunks=250, dry_run=False, commit_batches=False
            )

        self.assertGreater(report_fail["failed_pairs"], 0)
        self.assertEqual(res.state, "chunked")

        # Second attempt succeeds cleanly without duplicating chunks
        chunk_count_after_split = len(res.chunk_ids)
        calls = []
        with patch.object(
            type(self.env["llm.provider"]),
            "openai_embedding",
            _make_strict_openai_embedding_stub(calls),
        ):
            report_ok = collection.pgvector_repair_embeddings(
                batch_size=50, max_chunks=250, dry_run=False, commit_batches=False
            )

        self.assertEqual(report_ok["failed_pairs"], 0)
        self.assertEqual(report_ok["remaining_pairs"], 0)
        self.assertEqual(res.state, "ready")
        self.assertEqual(len(res.chunk_ids), chunk_count_after_split)
