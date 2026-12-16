import importlib.util
from pathlib import Path
from unittest.mock import patch

import numpy as np

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from ..fields import PgVector, format_vector_for_db, validate_and_normalize_vector


def _deterministic_vector(text, dim=8):
    """Return a deterministic nonzero unit-ish float vector of length ``dim``."""
    seed = sum((idx + 1) * ord(ch) for idx, ch in enumerate(text or "empty"))
    vec = [float(((seed + (i * 31)) % 97) + 1) / 100.0 for i in range(dim)]
    norm = sum(x * x for x in vec) ** 0.5
    return [x / norm for x in vec]


@tagged("llm_pgvector", "post_install", "-at_install")
class TestPgVectorEmbeddings(TransactionCase):
    """Real PostgreSQL PGVector persistence, validation, and repair tests (MH-1857)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        provider_services = cls.env["llm.provider"]._get_available_services()
        if provider_services:
            cls.provider = cls.env["llm.provider"].create(
                {
                    "name": "PGVector Test Provider",
                    "service": provider_services[0][0],
                }
            )
        else:
            with patch.object(
                type(cls.env["llm.provider"]),
                "_get_available_services",
                return_value=[("test_dummy", "Test Dummy")],
            ):
                cls.provider = cls.env["llm.provider"].create(
                    {
                        "name": "PGVector Test Provider",
                        "service": "test_dummy",
                    }
                )

        cls.embedding_model_a = cls.env["llm.model"].create(
            {
                "name": "test-embed-model-8d",
                "provider_id": cls.provider.id,
                "model_use": "embedding",
            }
        )
        cls.embedding_model_b = cls.env["llm.model"].create(
            {
                "name": "test-embed-model-12d",
                "provider_id": cls.provider.id,
                "model_use": "embedding",
            }
        )
        cls.store = cls.env["llm.store"].create(
            {
                "name": "PGVector Test Store",
                "service": "pgvector",
                "pgvector_index_method": "ivfflat",
            }
        )
        cls.partner_model_id = cls.env["ir.model"]._get_id("res.partner")

    def _create_resource_with_chunks(
        self, name, collections, chunk_texts, state="chunked"
    ):
        partner = self.env["res.partner"].create({"name": f"Partner {name}"})
        resource = self.env["llm.resource"].create(
            {
                "name": name,
                "model_id": self.partner_model_id,
                "res_id": partner.id,
                "state": state,
                "collection_ids": [(6, 0, collections.ids)],
            }
        )
        chunks = self.env["llm.knowledge.chunk"]
        for seq, text in enumerate(chunk_texts, start=1):
            chunks |= self.env["llm.knowledge.chunk"].create(
                {
                    "resource_id": resource.id,
                    "sequence": seq,
                    "content": text,
                }
            )
        return resource, chunks

    def _raw_db_embedding_info(self, chunk_id, model_id):
        self.env["llm.knowledge.chunk.embedding"].flush_model()
        self.env.cr.execute(
            """
            SELECT id, embedding IS NOT NULL, vector_dims(embedding), embedding::text
            FROM llm_knowledge_chunk_embedding
            WHERE chunk_id = %s AND embedding_model_id = %s
            """,
            (chunk_id, model_id),
        )
        return self.env.cr.fetchone()

    # ------------------------------------------------------------------
    # 1. PgVector field conversion & real DB roundtrip
    # ------------------------------------------------------------------

    def test_pgvector_field_create_write_read_roundtrip_non_1536_dim(self):
        """Store a known nonzero vector, flush, verify raw DB NOT NULL & dim, and ORM roundtrip."""
        collection = self.env["llm.knowledge.collection"].create(
            {
                "name": "Roundtrip Collection",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        _resource, chunks = self._create_resource_with_chunks(
            "Roundtrip Doc", collection, ["NAVIS-EX synthetic test chunk"]
        )
        chunk = chunks[0]
        known_vec = [0.25, 0.5, 0.75, 0.125, -0.5, 0.0, 0.25, 0.5]

        rec = self.env["llm.knowledge.chunk.embedding"].create(
            {
                "chunk_id": chunk.id,
                "embedding_model_id": self.embedding_model_a.id,
                "embedding": known_vec,
            }
        )
        rec.flush_recordset()

        row = self._raw_db_embedding_info(chunk.id, self.embedding_model_a.id)
        self.assertIsNotNone(row)
        _row_id, is_not_null, dims, raw_text = row
        self.assertTrue(is_not_null, "Stored PGVector column must be NOT NULL")
        self.assertEqual(dims, 8)
        self.assertTrue(raw_text.startswith("["))

        # Clear ORM cache and verify read roundtrip from PostgreSQL
        rec.invalidate_recordset(["embedding"])
        loaded = rec.embedding
        self.assertEqual(len(loaded), 8)
        for expected, actual in zip(known_vec, loaded, strict=True):
            self.assertAlmostEqual(expected, actual, places=5)

        # Update via write() with numpy array of a different dimension (no hardcoded 1536)
        updated_vec = np.array([1.0, 0.0, 0.5, -0.25, 0.75, 0.25], dtype=np.float32)
        rec.write({"embedding": updated_vec})
        rec.flush_recordset()
        row2 = self._raw_db_embedding_info(chunk.id, self.embedding_model_a.id)
        self.assertTrue(row2[1])
        self.assertEqual(row2[2], 6)

        # Intentional NULL (None/False) remains supported on the raw field
        rec.write({"embedding": None})
        rec.flush_recordset()
        row3 = self._raw_db_embedding_info(chunk.id, self.embedding_model_a.id)
        self.assertFalse(row3[1])

    def test_pgvector_field_rejects_invalid_non_null_vectors(self):
        """Invalid non-null vectors must raise ValueError, never silently store NULL."""
        field_any = PgVector(string="Any")
        field_dim4 = PgVector(string="Dim4", dimension=4)

        invalid_inputs = [
            [],
            (),
            "",
            "   ",
            "not-a-vector",
            True,
            [True, False],
            [1.0, float("nan")],
            [1.0, float("inf")],
            [1.0, float("-inf")],
            [1e300, 1.0],
            ["bad", "values"],
            np.array([]),
            np.array([[1.0, 2.0], [3.0, 4.0]]),
            np.array([True, False]),
            {"x": 1.0},
        ]
        for bad in invalid_inputs:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                field_any.convert_to_column(bad, None)
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                validate_and_normalize_vector(bad, allow_none=False)

        # Wrong dimension rejected
        with self.assertRaises(ValueError):
            field_dim4.convert_to_column([1.0, 2.0, 3.0], None)

        # Valid dimension accepted
        formatted = field_dim4.convert_to_column([1.0, 2.0, 3.0, 4.0], None)
        self.assertIsInstance(formatted, str)
        self.assertTrue(formatted.startswith("["))

        # None / False allowed only when allow_none=True
        self.assertIsNone(format_vector_for_db(None, allow_none=True))
        self.assertIsNone(format_vector_for_db(False, allow_none=True))
        with self.assertRaises(ValueError):
            format_vector_for_db(None, allow_none=False)
        with self.assertRaises(ValueError):
            format_vector_for_db(False, allow_none=False)

    # ------------------------------------------------------------------
    # 2. Store insert, search, validation, rollback & index isolation
    # ------------------------------------------------------------------

    def test_pgvector_insert_and_semantic_search_exact_similarity(self):
        """Inserted vectors are persisted NOT NULL and returned by semantic search with expected similarity."""
        collection = self.env["llm.knowledge.collection"].create(
            {
                "name": "Semantic Search Collection",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        _resource, chunks = self._create_resource_with_chunks(
            "NAVIS Synthetic Article",
            collection,
            ["Merge duplicate synthetic records", "Unrelated billing policy"],
        )
        v1 = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        v2 = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

        result = collection.insert_vectors(vectors=[v1, v2], ids=chunks.ids)
        self.assertEqual(result, chunks.ids)

        hits = collection.search_vectors(query_vector=v1, limit=5, min_similarity=0.5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], chunks[0].id)
        self.assertAlmostEqual(hits[0]["score"], 1.0, places=5)

        # Verify update/replace works cleanly
        v1_updated = [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        collection.insert_vectors(vectors=[v1_updated], ids=[chunks[0].id])
        hits_after = collection.search_vectors(
            query_vector=v1_updated, limit=5, min_similarity=0.9
        )
        self.assertEqual([h["id"] for h in hits_after], [chunks[0].id])

    def test_pgvector_batch_rollback_preserves_valid_existing_embeddings(self):
        """A failing batch update must roll back atomically and preserve valid previous vectors."""
        collection = self.env["llm.knowledge.collection"].create(
            {
                "name": "Rollback Collection",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        _resource, chunks = self._create_resource_with_chunks(
            "Rollback Doc", collection, ["Chunk 1", "Chunk 2"]
        )
        orig_v1 = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        orig_v2 = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        collection.insert_vectors(vectors=[orig_v1, orig_v2], ids=chunks.ids)

        # Case A: invalid vector in batch (pre-mutation validation rejects)
        with self.assertRaises(UserError):
            collection.insert_vectors(
                vectors=[[0.5] * 8, [float("nan")] * 8], ids=chunks.ids
            )

        # Case B: dimension mismatch against existing model/collection dimension
        with self.assertRaises(UserError):
            collection.insert_vectors(vectors=[[1.0, 0.0, 0.0]], ids=[chunks[0].id])

        # Case C: post-persistence failure inside savepoint rolls back unlink + create
        orig_create = type(self.env["llm.knowledge.chunk.embedding"]).create

        def _corrupt_create(model_self, vals_list):
            recs = orig_create(model_self, vals_list)
            # Simulate NULL landing in DB before post-persistence check
            model_self.env.cr.execute(
                "UPDATE llm_knowledge_chunk_embedding SET embedding = NULL WHERE id IN %s",
                (tuple(recs.ids),),
            )
            return recs

        with patch.object(
            type(self.env["llm.knowledge.chunk.embedding"]),
            "create",
            _corrupt_create,
        ):
            with self.assertRaises(UserError):
                collection.insert_vectors(
                    vectors=[[0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0]],
                    ids=[chunks[0].id],
                )

        # Original valid vectors MUST still be intact and searchable!
        hits = collection.search_vectors(
            query_vector=orig_v1, limit=5, min_similarity=0.95
        )
        self.assertEqual([h["id"] for h in hits], [chunks[0].id])
        row2 = self._raw_db_embedding_info(chunks[1].id, self.embedding_model_a.id)
        self.assertTrue(row2[1])
        self.assertEqual(row2[2], 8)

    def test_index_creation_failure_does_not_rollback_persisted_vectors(self):
        """Vector insertion succeeds and vectors remain searchable even if index creation fails."""
        collection = self.env["llm.knowledge.collection"].create(
            {
                "name": "Index Failure Isolation Collection",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        _resource, chunks = self._create_resource_with_chunks(
            "Index Failure Doc", collection, ["Searchable without index"]
        )
        vec = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0]

        with patch.object(
            type(self.store), "_create_vector_index", return_value=False
        ):
            inserted = collection.insert_vectors(vectors=[vec], ids=chunks.ids)
            self.assertEqual(inserted, chunks.ids)

        hits = collection.search_vectors(query_vector=vec, limit=5, min_similarity=0.9)
        self.assertEqual([h["id"] for h in hits], [chunks[0].id])

    # ------------------------------------------------------------------
    # 3. embed_resources & Ready state invariants
    # ------------------------------------------------------------------

    def test_embed_resources_rejects_bad_provider_and_store_failure_no_false_ready(self):
        """Provider count mismatch, NULL vector, or store returning False must never mark resource Ready."""
        collection = self.env["llm.knowledge.collection"].create(
            {
                "name": "Strict Ready Collection",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        resource, _chunks = self._create_resource_with_chunks(
            "Strict Doc", collection, ["Chunk A", "Chunk B"], state="chunked"
        )

        # 1. Provider returns wrong count (1 vector for 2 chunks)
        with patch.object(
            type(self.embedding_model_a),
            "embedding",
            return_value=[[1.0] * 8],
        ):
            res = collection.embed_resources()
            self.assertFalse(res["success"])
            self.assertEqual(res["processed_resources"], 0)
            self.assertEqual(resource.state, "chunked")

        # 2. Provider returns NULL vector
        with patch.object(
            type(self.embedding_model_a),
            "embedding",
            return_value=[[1.0] * 8, None],
        ):
            res = collection.embed_resources()
            self.assertFalse(res["success"])
            self.assertEqual(resource.state, "chunked")

        # 3. Store insert_vectors returns False
        with (
            patch.object(
                type(self.embedding_model_a),
                "embedding",
                side_effect=lambda texts: [_deterministic_vector(t, 8) for t in texts],
            ),
            patch.object(
                type(collection),
                "insert_vectors",
                return_value=False,
            ),
        ):
            res = collection.embed_resources()
            self.assertFalse(res["success"])
            self.assertEqual(resource.state, "chunked")

        # 4. Valid run transitions resource to Ready and updates vector_count
        with patch.object(
            type(self.embedding_model_a),
            "embedding",
            side_effect=lambda texts: [_deterministic_vector(t, 8) for t in texts],
        ):
            res = collection.embed_resources()
            self.assertTrue(res["success"])
            self.assertEqual(res["processed_resources"], 1)
            self.assertEqual(resource.state, "ready")
            self.assertEqual(collection.vector_count, 2)

    def test_multi_collection_resource_ready_only_when_all_models_embedded(self):
        """Resource in two PGVector collections with different models becomes Ready only after both embed."""
        col_a = self.env["llm.knowledge.collection"].create(
            {
                "name": "Multi Model Col A",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        col_b = self.env["llm.knowledge.collection"].create(
            {
                "name": "Multi Model Col B",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_b.id,
            }
        )
        resource, _chunks = self._create_resource_with_chunks(
            "Shared Dual-Model Doc", col_a | col_b, ["Dual model chunk"], state="chunked"
        )

        def _fake_embed(model_self, texts):
            dim = 8 if model_self.id == self.embedding_model_a.id else 12
            return [_deterministic_vector(t, dim) for t in texts]

        with patch.object(type(self.embedding_model_a), "embedding", _fake_embed):
            res_a = col_a.embed_resources()
            self.assertEqual(res_a["processed_chunks"], 1)
            # Not ready yet because col_b's model still lacks an embedding
            self.assertEqual(resource.state, "chunked")

            res_b = col_b.embed_resources()
            self.assertTrue(res_b["success"])
            self.assertEqual(resource.state, "ready")

    # ------------------------------------------------------------------
    # 4. Bounded, idempotent, deduplicated repair & migration
    # ------------------------------------------------------------------

    def test_repair_deduplicates_preserves_good_vectors_and_is_idempotent(self):
        """Repair rebuilds only NULL/missing vectors, deduplicates shared chunks, and is idempotent."""
        col_1 = self.env["llm.knowledge.collection"].create(
            {
                "name": "Repair Col 1 (Model A)",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        col_2 = self.env["llm.knowledge.collection"].create(
            {
                "name": "Repair Col 2 (Same Model A)",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        col_3 = self.env["llm.knowledge.collection"].create(
            {
                "name": "Repair Col 3 (Model B)",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_b.id,
            }
        )
        target_cols = col_1 | col_2 | col_3

        # 1. Healthy ready resource with valid existing vector (MUST remain untouched)
        healthy_res, healthy_chunks = self._create_resource_with_chunks(
            "Healthy Doc", col_1, ["Already valid chunk"], state="ready"
        )
        good_vec = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
        col_1.insert_vectors(vectors=[good_vec], ids=healthy_chunks.ids)
        healthy_row_before = self._raw_db_embedding_info(
            healthy_chunks[0].id, self.embedding_model_a.id
        )

        # 2. Falsely-ready resource with NULL embedding rows (mirrors production)
        null_res, null_chunks = self._create_resource_with_chunks(
            "False Ready NULL Doc",
            col_1,
            ["NULL chunk 1", "NULL chunk 2"],
            state="ready",
        )
        for ch in null_chunks:
            self.env.cr.execute(
                """
                INSERT INTO llm_knowledge_chunk_embedding
                    (chunk_id, embedding_model_id, resource_id, embedding, create_uid, write_uid, create_date, write_date)
                VALUES (%s, %s, %s, NULL, %s, %s, NOW(), NOW())
                """,
                (ch.id, self.embedding_model_a.id, null_res.id, self.env.uid, self.env.uid),
            )

        # 3. Falsely-ready shared resource in col_1 AND col_2 (same model A) with missing rows
        shared_res, shared_chunks = self._create_resource_with_chunks(
            "Shared Model A Doc",
            col_1 | col_2,
            ["Shared chunk alpha", "Shared chunk beta"],
            state="ready",
        )

        # 4. Falsely-ready resource in col_3 (model B) with missing row
        model_b_res, model_b_chunks = self._create_resource_with_chunks(
            "Model B Doc", col_3, ["Model B chunk"], state="ready"
        )

        # Preflight audit (read-only)
        audit = target_cols.pgvector_audit_embeddings()
        self.assertEqual(audit["totals"]["total_false_ready_resources"], 3)
        # 2 (null_res) + 2 (shared_res, deduplicated across col_1 & col_2!) + 1 (model_b_res) = 5
        self.assertEqual(audit["totals"]["deduplicated_pairs_to_repair"], 5)
        self.assertEqual(audit["totals"]["deduplicated_null_pairs"], 2)
        self.assertEqual(audit["totals"]["deduplicated_missing_pairs"], 3)
        self.assertGreater(audit["totals"]["estimated_total_tokens"], 0)

        call_log = []

        def _counting_embed(model_self, texts):
            call_log.append((model_self.id, list(texts)))
            dim = 8 if model_self.id == self.embedding_model_a.id else 12
            return [_deterministic_vector(t, dim) for t in texts]

        with patch.object(type(self.embedding_model_a), "embedding", _counting_embed):
            # Dry run makes zero provider calls and zero state changes
            dry = target_cols.pgvector_repair_embeddings(
                batch_size=2, max_chunks=10, dry_run=True, commit_batches=False
            )
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["repaired_pairs"], 0)
            self.assertEqual(dry["remaining_pairs"], 5)
            self.assertEqual(len(call_log), 0)
            self.assertEqual(null_res.state, "ready")

            # Bounded run 1: max_chunks=3 repairs 3 pairs, leaves 2 remaining
            run1 = target_cols.pgvector_repair_embeddings(
                batch_size=2, max_chunks=3, dry_run=False, commit_batches=False
            )
            self.assertEqual(run1["resources_reset_to_chunked"], 3)
            self.assertEqual(run1["repaired_pairs"], 3)
            self.assertEqual(run1["failed_pairs"], 0)
            self.assertEqual(run1["remaining_pairs"], 2)
            # Healthy resource stayed ready and its exact DB row ID & vector are untouched
            self.assertEqual(healthy_res.state, "ready")
            healthy_row_mid = self._raw_db_embedding_info(
                healthy_chunks[0].id, self.embedding_model_a.id
            )
            self.assertEqual(healthy_row_before[0], healthy_row_mid[0])
            self.assertEqual(healthy_row_before[3], healthy_row_mid[3])

            # Bounded run 2: finishes remaining 2 pairs
            run2 = target_cols.pgvector_repair_embeddings(
                batch_size=2, max_chunks=10, dry_run=False, commit_batches=False
            )
            self.assertEqual(run2["repaired_pairs"], 2)
            self.assertEqual(run2["failed_pairs"], 0)
            self.assertEqual(run2["remaining_pairs"], 0)
            self.assertEqual(run2["remaining_false_ready_resources"], 0)

            # Verify total texts sent to provider == exactly 5 (shared chunks embedded ONCE!)
            total_embedded_texts = sum(len(texts) for _mid, texts in call_log)
            self.assertEqual(total_embedded_texts, 5)

            # All resources are now legitimately ready
            self.assertEqual(healthy_res.state, "ready")
            self.assertEqual(null_res.state, "ready")
            self.assertEqual(shared_res.state, "ready")
            self.assertEqual(model_b_res.state, "ready")

            # Healthy row STILL untouched
            healthy_row_after = self._raw_db_embedding_info(
                healthy_chunks[0].id, self.embedding_model_a.id
            )
            self.assertEqual(healthy_row_before[0], healthy_row_after[0])
            self.assertEqual(healthy_row_before[3], healthy_row_after[3])

            # Verify vector_count updated on all collections
            self.assertEqual(col_1.vector_count, 5)
            self.assertEqual(col_2.vector_count, 2)
            self.assertEqual(col_3.vector_count, 1)

            # Idempotent re-run: 0 provider calls, 0 repaired pairs
            calls_before_rerun = len(call_log)
            run3 = target_cols.pgvector_repair_embeddings(
                batch_size=2, max_chunks=10, dry_run=False, commit_batches=False
            )
            self.assertEqual(run3["repaired_pairs"], 0)
            self.assertEqual(run3["remaining_pairs"], 0)
            self.assertEqual(len(call_log), calls_before_rerun)

    def test_repair_transient_failure_and_retry(self):
        """Transient provider failure leaves incomplete resource chunked; subsequent retry succeeds."""
        col = self.env["llm.knowledge.collection"].create(
            {
                "name": "Retry Collection",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        res, _chunks = self._create_resource_with_chunks(
            "Transient Failure Doc", col, ["Retry chunk 1", "Retry chunk 2"], state="ready"
        )

        # First attempt fails transiently
        with patch.object(
            type(self.embedding_model_a),
            "embedding",
            side_effect=RuntimeError("Transient 429 rate limit"),
        ):
            r1 = col.pgvector_repair_embeddings(
                batch_size=2, max_chunks=10, commit_batches=False
            )
            self.assertEqual(r1["repaired_pairs"], 0)
            self.assertEqual(r1["failed_pairs"], 2)
            self.assertEqual(r1["remaining_pairs"], 2)
            self.assertEqual(res.state, "chunked")
            self.assertEqual(len(r1["errors"]), 1)

        # Second attempt succeeds
        with patch.object(
            type(self.embedding_model_a),
            "embedding",
            side_effect=lambda texts: [_deterministic_vector(t, 8) for t in texts],
        ):
            r2 = col.pgvector_repair_embeddings(
                batch_size=2, max_chunks=10, commit_batches=False
            )
            self.assertEqual(r2["repaired_pairs"], 2)
            self.assertEqual(r2["failed_pairs"], 0)
            self.assertEqual(r2["remaining_pairs"], 0)
            self.assertEqual(res.state, "ready")

    def test_post_migrate_resets_only_false_ready_resources_idempotently(self):
        """Lightweight post-migrate SQL resets only false-ready PGVector resources without touching valid ones."""
        col = self.env["llm.knowledge.collection"].create(
            {
                "name": "Migration Test Col",
                "store_id": self.store.id,
                "embedding_model_id": self.embedding_model_a.id,
            }
        )
        good_res, good_chunks = self._create_resource_with_chunks(
            "Good Migrated Doc", col, ["Valid chunk"], state="ready"
        )
        col.insert_vectors(
            vectors=[_deterministic_vector("Valid chunk", 8)], ids=good_chunks.ids
        )
        bad_res, _bad_chunks = self._create_resource_with_chunks(
            "Bad Migrated Doc", col, ["Missing vector chunk"], state="ready"
        )
        self.env["llm.resource"].flush_model(["state"])
        self.env["llm.knowledge.chunk.embedding"].flush_model()

        mig_path = (
            Path(__file__).resolve().parent.parent
            / "migrations"
            / "19.0.1.1.0"
            / "post-migrate.py"
        )
        spec = importlib.util.spec_from_file_location("pgvector_post_migrate", mig_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        module.migrate(self.env.cr, "19.0.1.0.0")
        (good_res | bad_res).invalidate_recordset(["state"])

        self.assertEqual(good_res.state, "ready")
        self.assertEqual(bad_res.state, "chunked")

        # Re-running migration is a safe no-op
        module.migrate(self.env.cr, "19.0.1.0.0")
        (good_res | bad_res).invalidate_recordset(["state"])
        self.assertEqual(good_res.state, "ready")
        self.assertEqual(bad_res.state, "chunked")
