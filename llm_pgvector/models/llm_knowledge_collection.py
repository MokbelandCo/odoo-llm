import logging
import math
from collections import defaultdict

from odoo import _, models

from odoo.addons.llm.utils.embedding_limits import (
    classify_embedding_exception,
    has_meaningful_text,
)

_logger = logging.getLogger(__name__)


class LLMKnowledgeCollectionPgVector(models.Model):
    _inherit = "llm.knowledge.collection"

    def _get_target_pgvector_collections(self):
        """Return active PGVector collections from self, or all active PGVector collections if self is empty."""
        if self:
            return self.sudo().filtered(
                lambda c: c.store_id
                and c.store_id.service == "pgvector"
                and c.embedding_model_id
            )
        return (
            self.env["llm.knowledge.collection"]
            .sudo()
            .search(
                [
                    ("active", "=", True),
                    ("store_id.service", "=", "pgvector"),
                    ("embedding_model_id", "!=", False),
                ],
                order="id asc",
            )
        )

    def _filter_ready_resource_ids(self, candidate_resource_ids):
        """Ensure every chunk has a non-null PGVector row for all required active PGVector models."""
        verified_ids = super()._filter_ready_resource_ids(candidate_resource_ids)
        if not verified_ids:
            return set()

        # Check all active PGVector collections each candidate resource belongs to.
        self.env["llm.knowledge.collection"].flush_model(
            ["active", "store_id", "embedding_model_id", "resource_ids"]
        )
        self.env["llm.knowledge.chunk"].flush_model(["resource_id"])
        self.env["llm.knowledge.chunk.embedding"].flush_model(
            ["chunk_id", "embedding_model_id", "embedding"]
        )

        self.env.cr.execute(
            """
            SELECT DISTINCT c.resource_id
            FROM llm_knowledge_chunk c
            JOIN llm_knowledge_resource_collection_rel rel
              ON rel.resource_id = c.resource_id
            JOIN llm_knowledge_collection col
              ON col.id = rel.collection_id
            JOIN llm_store s
              ON s.id = col.store_id
            LEFT JOIN llm_knowledge_chunk_embedding e
              ON e.chunk_id = c.id
             AND e.embedding_model_id = col.embedding_model_id
             AND e.embedding IS NOT NULL
            WHERE c.resource_id IN %s
              AND col.active IS TRUE
              AND s.service = 'pgvector'
              AND col.embedding_model_id IS NOT NULL
              AND e.id IS NULL
            """,
            (tuple(verified_ids),),
        )
        incomplete_ids = {row[0] for row in self.env.cr.fetchall()}
        return verified_ids - incomplete_ids

    def refresh_stats(self):
        """Refresh vector_count for PGVector collections from actual non-null DB rows."""
        res = super().refresh_stats()
        pgvector_cols = self.sudo().filtered(
            lambda c: isinstance(c.id, int)
            and c.store_id
            and c.store_id.service == "pgvector"
            and c.embedding_model_id
        )
        if not pgvector_cols:
            return res

        self.env["llm.knowledge.chunk.embedding"].flush_model(
            ["chunk_id", "embedding_model_id", "embedding"]
        )
        self.env.cr.execute(
            """
            SELECT rel.collection_id, COUNT(DISTINCT e.chunk_id)
            FROM llm_knowledge_resource_collection_rel rel
            JOIN llm_knowledge_collection col
              ON col.id = rel.collection_id
            JOIN llm_knowledge_chunk c
              ON c.resource_id = rel.resource_id
            JOIN llm_knowledge_chunk_embedding e
              ON e.chunk_id = c.id
             AND e.embedding_model_id = col.embedding_model_id
             AND e.embedding IS NOT NULL
            WHERE rel.collection_id IN %s
            GROUP BY rel.collection_id
            """,
            (tuple(pgvector_cols.ids),),
        )
        counts = dict(self.env.cr.fetchall())
        for col in pgvector_cols:
            new_count = counts.get(col.id, 0)
            if col.vector_count != new_count:
                col.write({"vector_count": new_count})
        return res

    def _pgvector_find_false_ready_resource_ids(self, collections):
        """Return IDs of 'ready' resources in collections that have missing/NULL vectors, empty chunks, or no chunks."""
        if not collections:
            return []
        self.env["llm.resource"].flush_model(["state"])
        self.env["llm.knowledge.chunk"].flush_model(["resource_id", "content"])
        self.env["llm.knowledge.chunk.embedding"].flush_model(
            ["chunk_id", "embedding_model_id", "embedding"]
        )
        self.env.cr.execute(
            """
            SELECT DISTINCT r.id
            FROM llm_resource r
            JOIN llm_knowledge_resource_collection_rel rel
              ON rel.resource_id = r.id
            JOIN llm_knowledge_collection col
              ON col.id = rel.collection_id
            JOIN llm_store s
              ON s.id = col.store_id
            WHERE rel.collection_id IN %s
              AND r.state = 'ready'
              AND s.service = 'pgvector'
              AND col.embedding_model_id IS NOT NULL
              AND (
                  NOT EXISTS (
                      SELECT 1
                      FROM llm_knowledge_chunk c0
                      WHERE c0.resource_id = r.id
                  )
                  OR EXISTS (
                      SELECT 1
                      FROM llm_knowledge_chunk ce
                      WHERE ce.resource_id = r.id
                        AND TRIM(COALESCE(ce.content, '')) = ''
                  )
                  OR EXISTS (
                      SELECT 1
                      FROM llm_knowledge_chunk c
                      LEFT JOIN llm_knowledge_chunk_embedding e
                        ON e.chunk_id = c.id
                       AND e.embedding_model_id = col.embedding_model_id
                       AND e.embedding IS NOT NULL
                      WHERE c.resource_id = r.id
                        AND e.id IS NULL
                  )
              )
            ORDER BY r.id ASC
            """,
            (tuple(collections.ids),),
        )
        return [row[0] for row in self.env.cr.fetchall()]

    def _pgvector_scan_malformed_chunks(self, collections):
        """Read-only scan for empty/whitespace-only and oversized chunks across ``collections``.

        Returns a dict with:
        - ``empty_chunk_ids``: ordered list of distinct empty/whitespace-only chunk IDs
        - ``oversized_chunk_ids``: ordered list of distinct oversized chunk IDs
        - ``empty_by_col``: ``{collection_id: set(chunk_ids)}``
        - ``oversized_by_col``: ``{collection_id: set(chunk_ids)}``
        """
        empty_by_col = defaultdict(set)
        oversized_by_col = defaultdict(set)
        if not collections:
            return {
                "empty_chunk_ids": [],
                "oversized_chunk_ids": [],
                "empty_by_col": empty_by_col,
                "oversized_by_col": oversized_by_col,
            }

        self.env["llm.knowledge.chunk"].flush_model(["resource_id", "content"])
        self.env["llm.knowledge.chunk.embedding"].flush_model(
            ["chunk_id", "embedding_model_id", "embedding"]
        )
        cr = self.env.cr
        col_ids = tuple(collections.ids)

        # Model max_input_tokens lookup
        col_model_map = {c.id: c.embedding_model_id for c in collections}
        model_limits = {}
        for emb_model in collections.mapped("embedding_model_id"):
            model_limits[emb_model.id] = emb_model.get_embedding_limits()["max_input_tokens"]
        min_model_limit = min(model_limits.values()) if model_limits else 8192
        # Any chunk shorter than min_model_limit // 2 chars (and already embedded) cannot
        # realistically exceed max_input_tokens; we ALWAYS inspect all missing/NULL chunks too.
        char_threshold = max(1, min_model_limit // 2)

        cr.execute(
            """
            SELECT DISTINCT c.id, rel.collection_id, c.content
            FROM llm_knowledge_resource_collection_rel rel
            JOIN llm_knowledge_collection col ON col.id = rel.collection_id
            JOIN llm_knowledge_chunk c ON c.resource_id = rel.resource_id
            LEFT JOIN llm_knowledge_chunk_embedding e
              ON e.chunk_id = c.id
             AND e.embedding_model_id = col.embedding_model_id
            WHERE rel.collection_id IN %s
              AND (
                  TRIM(COALESCE(c.content, '')) = ''
                  OR LENGTH(COALESCE(c.content, '')) >= %s
                  OR e.id IS NULL
                  OR e.embedding IS NULL
              )
            ORDER BY c.id ASC
            """,
            (col_ids, char_threshold),
        )
        token_cache = {}
        empty_ids = set()
        oversized_ids = set()
        for chunk_id, col_id, content in cr.fetchall():
            if not has_meaningful_text(content):
                empty_ids.add(chunk_id)
                empty_by_col[col_id].add(chunk_id)
                continue
            emb_model = col_model_map.get(col_id)
            if not emb_model:
                continue
            cache_key = (chunk_id, emb_model.id)
            tok_count = token_cache.get(cache_key)
            if tok_count is None:
                tok_count = emb_model.count_embedding_tokens(content)
                token_cache[cache_key] = tok_count
            if tok_count > model_limits[emb_model.id]:
                oversized_ids.add(chunk_id)
                oversized_by_col[col_id].add(chunk_id)

        return {
            "empty_chunk_ids": sorted(empty_ids),
            "oversized_chunk_ids": sorted(oversized_ids),
            "empty_by_col": empty_by_col,
            "oversized_by_col": oversized_by_col,
        }

    def _pgvector_resequence_resource_chunks(self, resource):
        """Resequence all remaining chunks of ``resource`` cleanly (1..N) without changing IDs."""
        chunks = resource.chunk_ids.sudo().sorted(key=lambda c: (c.sequence, c.id))
        for seq, chunk in enumerate(chunks, start=1):
            if chunk.sequence != seq:
                chunk.write({"sequence": seq})

    def _pgvector_repair_empty_chunks(self, collections, empty_chunk_ids, max_items):
        """Remove legacy empty/whitespace-only chunks while preserving valid sibling chunks."""
        if not empty_chunk_ids or max_items <= 0:
            return {
                "empty_chunks_removed": 0,
                "empty_resources_handled": 0,
                "touched_resource_ids": set(),
                "errors": [],
            }

        target_ids = empty_chunk_ids[:max_items]
        Chunk = self.env["llm.knowledge.chunk"].sudo()
        chunks = Chunk.browse(target_ids).exists()
        by_resource = defaultdict(lambda: Chunk)
        for chunk in chunks:
            by_resource[chunk.resource_id] |= chunk

        removed = 0
        empty_resources_handled = 0
        touched_resource_ids = set()
        errors = []

        for resource, res_empty_chunks in by_resource.items():
            try:
                with self.env.cr.savepoint():
                    count_here = len(res_empty_chunks)
                    res_empty_chunks.unlink()
                    removed += count_here
                    touched_resource_ids.add(resource.id)

                    remaining_chunks = resource.sudo().chunk_ids
                    if remaining_chunks:
                        self._pgvector_resequence_resource_chunks(resource)
                    else:
                        if has_meaningful_text(resource.content):
                            resource.sudo().write({"state": "parsed"})
                            resource.sudo()._chunk_default()
                            if resource.sudo().chunk_ids:
                                resource.sudo().write(
                                    {
                                        "state": "chunked",
                                        "indexing_outcome": "pending",
                                        "indexing_outcome_reason": False,
                                    }
                                )
                            else:
                                resource.sudo()._mark_empty_content_outcome()
                                empty_resources_handled += 1
                        else:
                            resource.sudo()._mark_empty_content_outcome()
                            empty_resources_handled += 1
            except Exception as exc:  # noqa: BLE001
                err = f"empty_chunk_repair resource={resource.id}: {type(exc).__name__}: {exc}"
                _logger.error("PGVector empty chunk repair failed (%s)", err)
                errors.append(err)

        return {
            "empty_chunks_removed": removed,
            "empty_resources_handled": empty_resources_handled,
            "touched_resource_ids": touched_resource_ids,
            "errors": errors,
        }

    def _pgvector_repair_oversized_chunks(self, collections, oversized_chunk_ids, max_items):
        """Surgically replace oversized chunks with token-bounded splits, preserving valid siblings."""
        if not oversized_chunk_ids or max_items <= 0:
            return {
                "oversized_chunks_repaired": 0,
                "replacement_chunks_created": 0,
                "touched_resource_ids": set(),
                "errors": [],
            }

        target_ids = oversized_chunk_ids[:max_items]
        Chunk = self.env["llm.knowledge.chunk"].sudo()
        chunks = Chunk.browse(target_ids).exists()

        repaired = 0
        created_total = 0
        touched_resource_ids = set()
        errors = []

        for chunk in chunks:
            resource = chunk.resource_id.sudo()
            try:
                with self.env.cr.savepoint():
                    # Determine ALL active PGVector collections & embedding models for this resource
                    active_pg_cols = resource.collection_ids.sudo().filtered(
                        lambda c: c.active
                        and c.store_id
                        and c.store_id.service == "pgvector"
                        and c.embedding_model_id
                    )
                    required_models = (active_pg_cols | collections.filtered(
                        lambda c: resource.id in c.resource_ids.ids
                    )).mapped("embedding_model_id")

                    parts = resource._split_content_to_chunks(
                        chunk.content or "",
                        embedding_models=required_models,
                    )
                    if not parts:
                        # Fallback if content somehow had no meaningful text
                        chunk.unlink()
                        if not resource.chunk_ids and not has_meaningful_text(resource.content):
                            resource._mark_empty_content_outcome()
                        touched_resource_ids.add(resource.id)
                        repaired += 1
                        continue

                    # Preserve exact relative position of the oversized chunk among siblings
                    siblings = resource.chunk_ids.sudo().sorted(
                        key=lambda c: (c.sequence, c.id)
                    )
                    base_meta = dict(chunk.metadata or {})
                    total_parts = len(parts)
                    new_vals = []
                    for part_idx, part_text in enumerate(parts, start=1):
                        meta = dict(base_meta)
                        meta.update(
                            {
                                "repaired_from_chunk_id": chunk.id,
                                "split_part": part_idx,
                                "split_total": total_parts,
                            }
                        )
                        new_vals.append(
                            {
                                "resource_id": resource.id,
                                "sequence": chunk.sequence,
                                "content": part_text,
                                "metadata": meta,
                            }
                        )

                    new_chunks = Chunk.create(new_vals)
                    # Build deterministic ordered list replacing old chunk in-place
                    ordered_chunks = []
                    for sib in siblings:
                        if sib.id == chunk.id:
                            ordered_chunks.extend(new_chunks)
                        else:
                            ordered_chunks.append(sib)

                    chunk.unlink()
                    for seq, item in enumerate(ordered_chunks, start=1):
                        if item.sequence != seq:
                            item.write({"sequence": seq})

                    if resource.state != "chunked":
                        resource.write({"state": "chunked"})

                    repaired += 1
                    created_total += len(new_chunks)
                    touched_resource_ids.add(resource.id)
            except Exception as exc:  # noqa: BLE001
                err = f"oversized_chunk_repair chunk={chunk.id} resource={resource.id}: {type(exc).__name__}: {exc}"
                _logger.error("PGVector oversized chunk repair failed (%s)", err)
                errors.append(err)

        return {
            "oversized_chunks_repaired": repaired,
            "replacement_chunks_created": created_total,
            "touched_resource_ids": touched_resource_ids,
            "errors": errors,
        }

    def pgvector_audit_embeddings(self):
        """Read-only preflight and post-repair audit across PGVector collections.

        Returns per-collection counts and deduplicated global (chunk_id, embedding_model_id)
        repair counts with approximate character/token volume estimates.
        """
        collections = self._get_target_pgvector_collections()
        if not collections:
            return {
                "collections": [],
                "totals": {
                    "collection_count": 0,
                    "total_false_ready_resources": 0,
                    "deduplicated_pairs_to_repair": 0,
                    "deduplicated_null_pairs": 0,
                    "deduplicated_missing_pairs": 0,
                    "empty_chunks": 0,
                    "oversized_chunks": 0,
                    "empty_content_resources": 0,
                    "estimated_total_chars": 0,
                    "estimated_total_tokens": 0,
                    "by_embedding_model": {},
                },
            }

        self.env["llm.knowledge.collection"].flush_model(
            ["active", "store_id", "embedding_model_id", "resource_ids"]
        )
        self.env["llm.resource"].flush_model(["state", "collection_ids"])
        self.env["llm.knowledge.chunk"].flush_model(["resource_id", "content"])
        self.env["llm.knowledge.chunk.embedding"].flush_model(
            ["chunk_id", "embedding_model_id", "embedding"]
        )

        cr = self.env.cr
        col_ids = tuple(collections.ids)

        # Resource state counts per collection
        cr.execute(
            """
            SELECT rel.collection_id,
                   COUNT(DISTINCT r.id) AS total_resources,
                   COUNT(DISTINCT r.id) FILTER (WHERE r.state = 'ready') AS ready_resources,
                   COUNT(DISTINCT r.id) FILTER (WHERE r.state = 'chunked') AS chunked_resources
            FROM llm_knowledge_resource_collection_rel rel
            JOIN llm_resource r ON r.id = rel.resource_id
            WHERE rel.collection_id IN %s
            GROUP BY rel.collection_id
            """,
            (col_ids,),
        )
        res_stats = {
            row[0]: {
                "total_resources": row[1],
                "ready_resources": row[2],
                "chunked_resources": row[3],
            }
            for row in cr.fetchall()
        }

        # Chunk & embedding status counts per collection
        cr.execute(
            """
            SELECT rel.collection_id,
                   COUNT(DISTINCT c.id) AS total_chunks,
                   COUNT(DISTINCT c.id) FILTER (WHERE e.id IS NOT NULL AND e.embedding IS NOT NULL) AS valid_embeddings,
                   COUNT(DISTINCT c.id) FILTER (WHERE e.id IS NOT NULL AND e.embedding IS NULL) AS null_embeddings,
                   COUNT(DISTINCT c.id) FILTER (WHERE e.id IS NULL) AS missing_embeddings
            FROM llm_knowledge_resource_collection_rel rel
            JOIN llm_knowledge_collection col ON col.id = rel.collection_id
            JOIN llm_knowledge_chunk c ON c.resource_id = rel.resource_id
            LEFT JOIN llm_knowledge_chunk_embedding e
              ON e.chunk_id = c.id
             AND e.embedding_model_id = col.embedding_model_id
            WHERE rel.collection_id IN %s
            GROUP BY rel.collection_id
            """,
            (col_ids,),
        )
        chunk_stats = {
            row[0]: {
                "total_chunks": row[1],
                "valid_embeddings": row[2],
                "null_embeddings": row[3],
                "missing_embeddings": row[4],
            }
            for row in cr.fetchall()
        }

        # False-ready resource counts per collection
        cr.execute(
            """
            SELECT rel.collection_id, COUNT(DISTINCT r.id)
            FROM llm_knowledge_resource_collection_rel rel
            JOIN llm_knowledge_collection col ON col.id = rel.collection_id
            JOIN llm_resource r ON r.id = rel.resource_id
            WHERE rel.collection_id IN %s
              AND r.state = 'ready'
              AND (
                  NOT EXISTS (
                      SELECT 1 FROM llm_knowledge_chunk c0 WHERE c0.resource_id = r.id
                  )
                  OR EXISTS (
                      SELECT 1
                      FROM llm_knowledge_chunk c
                      LEFT JOIN llm_knowledge_chunk_embedding e
                        ON e.chunk_id = c.id
                       AND e.embedding_model_id = col.embedding_model_id
                       AND e.embedding IS NOT NULL
                      WHERE c.resource_id = r.id
                        AND e.id IS NULL
                  )
              )
            GROUP BY rel.collection_id
            """,
            (col_ids,),
        )
        false_ready_by_col = dict(cr.fetchall())

        # Deduplicated (chunk_id, embedding_model_id) pairs needing repair, grouped by model
        cr.execute(
            """
            WITH distinct_pairs AS (
                SELECT DISTINCT
                    c.id AS chunk_id,
                    col.embedding_model_id AS embedding_model_id,
                    COALESCE(LENGTH(c.content), 0) AS content_chars,
                    (e.id IS NOT NULL) AS has_null_row
                FROM llm_knowledge_resource_collection_rel rel
                JOIN llm_knowledge_collection col ON col.id = rel.collection_id
                JOIN llm_knowledge_chunk c ON c.resource_id = rel.resource_id
                LEFT JOIN llm_knowledge_chunk_embedding e
                  ON e.chunk_id = c.id
                 AND e.embedding_model_id = col.embedding_model_id
                WHERE rel.collection_id IN %s
                  AND (e.id IS NULL OR e.embedding IS NULL)
            )
            SELECT embedding_model_id,
                   COUNT(*) AS pairs_to_repair,
                   COUNT(*) FILTER (WHERE has_null_row) AS null_pairs,
                   COUNT(*) FILTER (WHERE NOT has_null_row) AS missing_pairs,
                   COALESCE(SUM(content_chars), 0) AS total_chars
            FROM distinct_pairs
            GROUP BY embedding_model_id
            ORDER BY embedding_model_id ASC
            """,
            (col_ids,),
        )
        distinct_rows = cr.fetchall()
        by_model = {}
        total_pairs = 0
        total_null_pairs = 0
        total_missing_pairs = 0
        total_chars = 0
        model_names = {
            c.embedding_model_id.id: c.embedding_model_id.name for c in collections
        }
        for model_id, pairs, null_p, missing_p, chars in distinct_rows:
            est_tokens = int(math.ceil(chars / 4.0)) if chars else 0
            by_model[model_id] = {
                "embedding_model_id": model_id,
                "embedding_model_name": model_names.get(model_id, str(model_id)),
                "pairs_to_repair": pairs,
                "null_pairs": null_p,
                "missing_pairs": missing_p,
                "estimated_chars": chars,
                "estimated_tokens": est_tokens,
            }
            total_pairs += pairs
            total_null_pairs += null_p
            total_missing_pairs += missing_p
            total_chars += chars

        false_ready_global = self._pgvector_find_false_ready_resource_ids(collections)
        malformed = self._pgvector_scan_malformed_chunks(collections)
        empty_by_col = malformed["empty_by_col"]
        oversized_by_col = malformed["oversized_by_col"]

        self.env["llm.resource"].flush_model(["indexing_outcome"])
        cr.execute(
            """
            SELECT rel.collection_id,
                   COUNT(DISTINCT r.id) FILTER (WHERE r.indexing_outcome = 'empty_content')
            FROM llm_knowledge_resource_collection_rel rel
            JOIN llm_resource r ON r.id = rel.resource_id
            WHERE rel.collection_id IN %s
            GROUP BY rel.collection_id
            """,
            (col_ids,),
        )
        empty_content_by_col = dict(cr.fetchall())
        cr.execute(
            """
            SELECT COUNT(DISTINCT r.id)
            FROM llm_knowledge_resource_collection_rel rel
            JOIN llm_resource r ON r.id = rel.resource_id
            WHERE rel.collection_id IN %s
              AND r.indexing_outcome = 'empty_content'
            """,
            (col_ids,),
        )
        empty_content_global = cr.fetchone()[0] or 0

        collection_reports = []
        for col in collections:
            r_stat = res_stats.get(col.id, {})
            c_stat = chunk_stats.get(col.id, {})
            null_emb = c_stat.get("null_embeddings", 0)
            missing_emb = c_stat.get("missing_embeddings", 0)
            collection_reports.append(
                {
                    "collection_id": col.id,
                    "collection_name": col.name,
                    "store_id": col.store_id.id,
                    "embedding_model_id": col.embedding_model_id.id,
                    "embedding_model_name": col.embedding_model_id.name,
                    "vector_count": col.vector_count,
                    "total_resources": r_stat.get("total_resources", 0),
                    "ready_resources": r_stat.get("ready_resources", 0),
                    "chunked_resources": r_stat.get("chunked_resources", 0),
                    "false_ready_resources": false_ready_by_col.get(col.id, 0),
                    "empty_content_resources": empty_content_by_col.get(col.id, 0),
                    "total_chunks": c_stat.get("total_chunks", 0),
                    "empty_chunks": len(empty_by_col.get(col.id, ())),
                    "oversized_chunks": len(oversized_by_col.get(col.id, ())),
                    "valid_embeddings": c_stat.get("valid_embeddings", 0),
                    "null_embeddings": null_emb,
                    "missing_embeddings": missing_emb,
                    "invalid_or_missing_chunks": null_emb + missing_emb,
                }
            )

        return {
            "collections": collection_reports,
            "totals": {
                "collection_count": len(collections),
                "total_false_ready_resources": len(false_ready_global),
                "deduplicated_pairs_to_repair": total_pairs,
                "deduplicated_null_pairs": total_null_pairs,
                "deduplicated_missing_pairs": total_missing_pairs,
                "empty_chunks": len(malformed["empty_chunk_ids"]),
                "oversized_chunks": len(malformed["oversized_chunk_ids"]),
                "empty_content_resources": empty_content_global,
                "estimated_total_chars": total_chars,
                "estimated_total_tokens": int(math.ceil(total_chars / 4.0))
                if total_chars
                else 0,
                "by_embedding_model": by_model,
            },
        }

    def pgvector_reset_false_ready_resources(self):
        """Reset only falsely-ready resources in target PGVector collections back to 'chunked'.

        Preserves all resource/chunk IDs, valid existing embeddings, and ACLs.
        """
        collections = self._get_target_pgvector_collections()
        false_ready_ids = self._pgvector_find_false_ready_resource_ids(collections)
        if false_ready_ids:
            self.env["llm.resource"].sudo().browse(false_ready_ids).write(
                {"state": "chunked"}
            )
            _logger.info(
                "Reset %d falsely-ready resource(s) to 'chunked' across %d PGVector collection(s).",
                len(false_ready_ids),
                len(collections),
            )
        return false_ready_ids

    def pgvector_repair_embeddings(
        self,
        batch_size=50,
        max_chunks=500,
        dry_run=False,
        reset_false_ready=True,
        commit_batches=True,
    ):
        """Idempotently repair missing or NULL PGVector embeddings in bounded batches.

        - Preserves all valid existing non-null embeddings, resource/chunk IDs, and ACLs.
        - Does not delete/recreate collections or drop vector indexes.
        - Deduplicates shared chunks across collections sharing the same embedding model.
        - Bounds total work per run via ``max_chunks`` and ``batch_size``.
        - Resumable: each successful batch can be committed independently and failed
          batches leave affected resources in 'chunked' state for retry.
        """
        batch_size = max(1, int(batch_size or 50))
        max_chunks = max(1, int(max_chunks or 500))
        should_commit = bool(commit_batches) and (
            getattr(self.env.cr.commit, "__name__", None) != "forbidden"
        )

        collections = self._get_target_pgvector_collections()
        before_audit = collections.pgvector_audit_embeddings()

        if dry_run or not collections:
            return {
                "dry_run": bool(dry_run),
                "before": before_audit["totals"],
                "attempted_pairs": 0,
                "repaired_pairs": 0,
                "failed_pairs": 0,
                "skipped_pairs": 0,
                "unresolved_pairs": 0,
                "empty_chunks_removed": 0,
                "oversized_chunks_repaired": 0,
                "replacement_chunks_created": 0,
                "empty_resources_handled": 0,
                "resources_reset_to_chunked": 0,
                "resources_marked_ready": 0,
                "remaining_pairs": before_audit["totals"][
                    "deduplicated_pairs_to_repair"
                ],
                "remaining_empty_chunks": before_audit["totals"].get("empty_chunks", 0),
                "remaining_oversized_chunks": before_audit["totals"].get(
                    "oversized_chunks", 0
                ),
                "remaining_false_ready_resources": before_audit["totals"][
                    "total_false_ready_resources"
                ],
                "estimated_tokens_processed": 0,
                "estimated_tokens_remaining": before_audit["totals"][
                    "estimated_total_tokens"
                ],
                "errors": [],
                "collections": before_audit["collections"],
            }

        errors = []
        touched_resource_ids = set()

        # Step 1a: Reset falsely-ready resources to 'chunked' without touching valid ones.
        reset_ids = []
        if reset_false_ready:
            reset_ids = collections.pgvector_reset_false_ready_resources()
            touched_resource_ids.update(reset_ids)
            if reset_ids and should_commit:
                self.env.cr.commit()

        # Step 1b & 1c: Surgically repair legacy empty and oversized chunks before embedding.
        malformed = self._pgvector_scan_malformed_chunks(collections)
        empty_repair = self._pgvector_repair_empty_chunks(
            collections, malformed["empty_chunk_ids"], max_items=max_chunks
        )
        touched_resource_ids.update(empty_repair["touched_resource_ids"])
        errors.extend(empty_repair["errors"])
        if empty_repair["empty_chunks_removed"] and should_commit:
            self.env.cr.commit()

        remaining_malformed_budget = max(
            0, max_chunks - empty_repair["empty_chunks_removed"]
        )
        oversized_repair = self._pgvector_repair_oversized_chunks(
            collections,
            malformed["oversized_chunk_ids"],
            max_items=remaining_malformed_budget,
        )
        touched_resource_ids.update(oversized_repair["touched_resource_ids"])
        errors.extend(oversized_repair["errors"])
        if oversized_repair["oversized_chunks_repaired"] and should_commit:
            self.env.cr.commit()

        # Step 2: Select bounded, deduplicated (chunk_id, embedding_model_id) pairs needing repair.
        # Pick one representative collection_id per (chunk_id, embedding_model_id) so shared
        # chunks are embedded exactly once per embedding model.
        self.env["llm.knowledge.chunk"].flush_model(["resource_id", "content"])
        cr = self.env.cr
        cr.execute(
            """
            SELECT c.id AS chunk_id,
                   col.embedding_model_id AS embedding_model_id,
                   MIN(col.id) AS collection_id,
                   c.resource_id AS resource_id
            FROM llm_knowledge_resource_collection_rel rel
            JOIN llm_knowledge_collection col ON col.id = rel.collection_id
            JOIN llm_knowledge_chunk c ON c.resource_id = rel.resource_id
            LEFT JOIN llm_knowledge_chunk_embedding e
              ON e.chunk_id = c.id
             AND e.embedding_model_id = col.embedding_model_id
            WHERE rel.collection_id IN %s
              AND (e.id IS NULL OR e.embedding IS NULL)
            GROUP BY c.id, col.embedding_model_id, c.resource_id
            ORDER BY col.embedding_model_id ASC, c.id ASC
            LIMIT %s
            """,
            (tuple(collections.ids), max_chunks),
        )
        rows = cr.fetchall()

        # Group pairs by (embedding_model_id, representative_collection_id)
        grouped = defaultdict(list)
        for chunk_id, model_id, col_id, res_id in rows:
            grouped[(model_id, col_id)].append(chunk_id)
            touched_resource_ids.add(res_id)

        attempted_pairs = 0
        repaired_pairs = 0
        failed_pairs = 0
        skipped_pairs = 0
        unresolved_pairs = 0
        processed_chars = 0

        Chunk = self.env["llm.knowledge.chunk"].sudo()
        Collection = self.env["llm.knowledge.collection"].sudo()

        for (model_id, rep_col_id), chunk_ids in grouped.items():
            rep_collection = Collection.browse(rep_col_id)
            embedding_model = rep_collection.embedding_model_id
            emb_limits = embedding_model.get_embedding_limits()
            max_input_tokens = emb_limits["max_input_tokens"]

            all_chunks = Chunk.browse(chunk_ids)
            by_id = {c.id: c for c in all_chunks}
            ordered_all = [by_id[cid] for cid in chunk_ids if cid in by_id]

            # Defensively filter any still-invalid chunks before provider call
            eligible_chunks = []
            for chunk in ordered_all:
                if not has_meaningful_text(chunk.content):
                    skipped_pairs += 1
                    unresolved_pairs += 1
                    errors.append(
                        f"model={model_id} chunk={chunk.id} class=invalid_input retryable=False: empty content"
                    )
                    continue
                tok_count = embedding_model.count_embedding_tokens(chunk.content)
                if tok_count > max_input_tokens:
                    skipped_pairs += 1
                    unresolved_pairs += 1
                    errors.append(
                        f"model={model_id} chunk={chunk.id} class=input_too_long retryable=False: {tok_count} > {max_input_tokens} tokens"
                    )
                    continue
                eligible_chunks.append(chunk)

            for ordered_chunks in rep_collection._iter_embedding_batches(
                eligible_chunks, batch_size
            ):
                if not ordered_chunks:
                    continue

                texts = [c.content or "" for c in ordered_chunks]
                ordered_ids = [c.id for c in ordered_chunks]
                attempted_pairs += len(ordered_ids)
                batch_chars = sum(len(t) for t in texts)

                try:
                    raw_embeddings = embedding_model.embedding(texts)
                    validated_vectors = rep_collection._validate_embedding_batch(
                        raw_embeddings, len(ordered_ids)
                    )
                    with self.env.cr.savepoint():
                        insert_result = rep_collection.insert_vectors(
                            vectors=validated_vectors,
                            ids=ordered_ids,
                        )
                        rep_collection._validate_insert_vectors_result(
                            insert_result, ordered_ids
                        )
                    repaired_pairs += len(ordered_ids)
                    processed_chars += batch_chars
                    if should_commit:
                        self.env.cr.commit()
                except Exception as exc:
                    error_class, retryable = classify_embedding_exception(exc)
                    failed_pairs += len(ordered_ids)
                    if not retryable:
                        unresolved_pairs += len(ordered_ids)
                    err_summary = (
                        f"model={model_id} collection={rep_col_id} "
                        f"batch_size={len(ordered_ids)} class={error_class} "
                        f"retryable={retryable}: {type(exc).__name__}: {exc}"
                    )
                    _logger.error("PGVector repair batch failed (%s)", err_summary)
                    errors.append(err_summary)

        # Step 3: Promote chunked resources in target collections that now have 100% valid vectors.
        cr.execute(
            """
            SELECT DISTINCT r.id
            FROM llm_resource r
            JOIN llm_knowledge_resource_collection_rel rel
              ON rel.resource_id = r.id
            WHERE rel.collection_id IN %s
              AND r.state = 'chunked'
            """,
            (tuple(collections.ids),),
        )
        chunked_candidate_ids = {row[0] for row in cr.fetchall()} | touched_resource_ids
        # Filter to resources currently in 'chunked' state
        chunked_resources = (
            self.env["llm.resource"]
            .sudo()
            .browse(list(chunked_candidate_ids))
            .filtered(lambda r: r.state == "chunked")
        )
        ready_ids = (
            collections[0]._filter_ready_resource_ids(set(chunked_resources.ids))
            if chunked_resources
            else set()
        )
        if ready_ids:
            self.env["llm.resource"].sudo().browse(list(ready_ids)).write(
                {
                    "state": "ready",
                    "indexing_outcome": "ok",
                    "indexing_outcome_reason": False,
                }
            )

        # Step 4: Refresh vector_count stats and commit final state updates.
        collections.refresh_stats()
        if should_commit:
            self.env.cr.commit()

        after_audit = collections.pgvector_audit_embeddings()
        return {
            "dry_run": False,
            "before": before_audit["totals"],
            "attempted_pairs": attempted_pairs,
            "repaired_pairs": repaired_pairs,
            "failed_pairs": failed_pairs,
            "skipped_pairs": skipped_pairs,
            "unresolved_pairs": unresolved_pairs,
            "empty_chunks_removed": empty_repair["empty_chunks_removed"],
            "oversized_chunks_repaired": oversized_repair["oversized_chunks_repaired"],
            "replacement_chunks_created": oversized_repair["replacement_chunks_created"],
            "empty_resources_handled": empty_repair["empty_resources_handled"],
            "resources_reset_to_chunked": len(reset_ids),
            "resources_marked_ready": len(ready_ids),
            "remaining_pairs": after_audit["totals"]["deduplicated_pairs_to_repair"],
            "remaining_empty_chunks": after_audit["totals"].get("empty_chunks", 0),
            "remaining_oversized_chunks": after_audit["totals"].get(
                "oversized_chunks", 0
            ),
            "remaining_false_ready_resources": after_audit["totals"][
                "total_false_ready_resources"
            ],
            "estimated_tokens_processed": int(math.ceil(processed_chars / 4.0))
            if processed_chars
            else 0,
            "estimated_tokens_remaining": after_audit["totals"][
                "estimated_total_tokens"
            ],
            "errors": errors,
            "collections": after_audit["collections"],
        }

    def action_pgvector_repair_embeddings(self):
        """UI action to run a bounded PGVector embedding repair on selected collection(s)."""
        report = self.pgvector_repair_embeddings(batch_size=50, max_chunks=250)
        message = _(
            "Repaired %(repaired)d chunk embedding(s) (failed: %(failed)d, "
            "remaining: %(remaining)d, resources marked ready: %(ready)d)."
        ) % {
            "repaired": report["repaired_pairs"],
            "failed": report["failed_pairs"],
            "remaining": report["remaining_pairs"],
            "ready": report["resources_marked_ready"],
        }
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("PGVector Embedding Repair"),
                "message": message,
                "type": "warning" if report["failed_pairs"] else "success",
                "sticky": False,
            },
        }
