# MH-1857: PGVector Embedding Persistence Fix & Bounded Repair Runbook

## Overview

In `odoo-llm` (`llm_pgvector`), `PgVector.convert_to_column` previously called `Vector._to_db(value, self.dimension)`. With `pgvector==0.5.1` (and other 0.3+/0.4+/0.5+ releases where `Vector._to_db` takes a single value argument), every insert raised `TypeError`, logged a warning, and silently stored `NULL` in `llm_knowledge_chunk_embedding.embedding`, while `embed_resources` unconditionally marked resources `ready`.

This release:
1. Fixes `PgVector` serialization/deserialization using the public `pgvector.Vector` API with strict validation (no silent `NULL` on invalid non-null vectors; intentional `None`/`False` preserved for raw field consumers).
2. Makes `pgvector_insert_vectors` atomic per batch inside a savepoint with post-persistence PostgreSQL verification (`embedding IS NOT NULL` and `vector_dims(embedding) == batch_dim`) and an explicit return contract (`list[int]`).
3. Isolates `_create_vector_index` DDL in its own savepoint so index errors never roll back persisted vectors.
4. Validates provider responses and only transitions `llm.resource` to `ready` when all chunks have non-null embeddings for every required active PGVector collection model.
5. Ships a lightweight, idempotent `19.0.1.1.0` `post-migrate.py` that resets only affected falsely-ready resources to `chunked` (zero external API calls during upgrade).
6. Provides read-only audit (`pgvector_audit_embeddings`) and bounded, deduplicated, idempotent repair (`pgvector_repair_embeddings`) plus an explicit bounded cron (`ir_cron_llm_pgvector_repair_embeddings`, inactive by default).

> **Important Cron Distinction:**
> The RAG repair cron is **`LLM Knowledge (PGVector): Repair missing/NULL RAG embeddings (bounded)`** (`llm_pgvector.ir_cron_llm_pgvector_repair_embeddings`).
> Do **not** confuse it with `ai_lookup`'s unrelated **`AI: Compute All Model Embeddings`** cron, which serves AI Lookup model metadata and does not repair `llm_knowledge_chunk_embedding` RAG vectors.

---

## Step 1: Read-Only Preflight Verification (Before Repair)

### Option A: Read-only SQL

```sql
-- Per-collection PGVector embedding health
SELECT
    col.id AS collection_id,
    col.name AS collection_name,
    col.embedding_model_id,
    COUNT(DISTINCT rel.resource_id) AS total_resources,
    COUNT(DISTINCT r.id) FILTER (WHERE r.state = 'ready') AS ready_resources,
    COUNT(DISTINCT r.id) FILTER (WHERE r.state = 'chunked') AS chunked_resources,
    COUNT(DISTINCT c.id) AS total_chunks,
    COUNT(DISTINCT c.id) FILTER (WHERE e.id IS NOT NULL AND e.embedding IS NOT NULL) AS valid_vectors,
    COUNT(DISTINCT c.id) FILTER (WHERE e.id IS NOT NULL AND e.embedding IS NULL) AS null_vectors,
    COUNT(DISTINCT c.id) FILTER (WHERE e.id IS NULL) AS missing_vectors
FROM llm_knowledge_collection col
JOIN llm_store s ON s.id = col.store_id
LEFT JOIN llm_knowledge_resource_collection_rel rel ON rel.collection_id = col.id
LEFT JOIN llm_resource r ON r.id = rel.resource_id
LEFT JOIN llm_knowledge_chunk c ON c.resource_id = rel.resource_id
LEFT JOIN llm_knowledge_chunk_embedding e
  ON e.chunk_id = c.id
 AND e.embedding_model_id = col.embedding_model_id
WHERE col.active IS TRUE
  AND s.service = 'pgvector'
GROUP BY col.id, col.name, col.embedding_model_id
ORDER BY col.id;
```

### Option B: Read-only ORM Audit (includes deduplicated counts & token estimates)

```python
# Inside `odoo shell -d <db>`
audit = env["llm.knowledge.collection"].pgvector_audit_embeddings()
import pprint
pprint.pprint(audit)
```

---

## Step 2: Deploy & Upgrade Modules

1. Deploy the updated image containing the pinned `odoo-llm` revision.
2. Upgrade `llm_knowledge` and `llm_pgvector` (`-u llm_knowledge,llm_pgvector`).
   - `llm_pgvector/migrations/19.0.1.1.0/post-migrate.py` runs pure SQL to reset only falsely-ready PGVector resources to `chunked`.
   - No external embedding API calls are made during module upgrade.
   - All existing valid non-null vectors, resource/chunk IDs, and article ACLs remain untouched.

---

## Step 3: Trigger & Monitor Bounded Repair

### Dry-Run First (Zero Writes, Zero Provider Calls)

```python
report = env["llm.knowledge.collection"].pgvector_repair_embeddings(
    batch_size=50,
    max_chunks=250,
    dry_run=True,
)
import pprint
pprint.pprint(report)
```

### Option A: Bounded Scheduled Cron (Recommended for Large Collections)

1. In Odoo Settings → Technical → Automation → Scheduled Actions, open:
   **`LLM Knowledge (PGVector): Repair missing/NULL RAG embeddings (bounded)`**.
2. Review parameters in the Python code (`batch_size=50, max_chunks=250`, every 5 minutes).
3. Activate the cron. Each run commits per batch, deduplicates shared chunks per `embedding_model_id`, preserves all valid vectors, and promotes resources to `ready` only once 100% of their chunks have verified non-null vectors across all required PGVector models.
4. Monitor progress via `pgvector_audit_embeddings()` until `totals.deduplicated_pairs_to_repair == 0` and `totals.total_false_ready_resources == 0`.
5. Deactivate the cron once repair is complete (or leave it inactive; when `remaining_pairs == 0`, runs are fast read-only no-ops).

### Option B: Explicit Bounded Shell Run (Single Collection or All Collections)

```python
# Repair a single collection first (e.g., collection 9 - MH Knowledge Base)
col9 = env["llm.knowledge.collection"].browse(9)
report = col9.pgvector_repair_embeddings(batch_size=50, max_chunks=250)
print(report["repaired_pairs"], report["failed_pairs"], report["remaining_pairs"])
```

---

## Step 4: Post-Repair Verification

1. Re-run `env["llm.knowledge.collection"].pgvector_audit_embeddings()`:
   - Confirm `deduplicated_pairs_to_repair == 0`, `deduplicated_null_pairs == 0`, `deduplicated_missing_pairs == 0`, `total_false_ready_resources == 0`.
   - Confirm each collection's `vector_count` matches `valid_embeddings`.
2. Re-run the read-only SQL query from Step 1 and confirm `null_vectors == 0` and `missing_vectors == 0`.
3. Verify semantic retrieval end-to-end (direct internal `knowledge_retriever` and authenticated portal MCP `knowledge_retriever`):
   - Confirm `examined_candidates > 0` and `total_chunks > 0` for permitted published articles.
   - Confirm unauthorized/unpublished/internal articles remain excluded.

---

## Dependencies & Odoo 17 / 18 Parity Notes

- **Verified runtime dependency**: `pgvector==0.5.1` (Python), `tiktoken` (`cl100k_base`), and PostgreSQL `vector` extension `0.6.0`.
- **Odoo 17 / 18 parity**: `mokbelhealth/17.0` and `upstream/18.0` branches of `odoo-llm` share the same `PgVector.convert_to_column` bug (`Vector._to_db(value, self.dimension)`) whenever deployed with modern `pgvector` Python releases. Backporting `fields.py`, `llm_store_pgvector.py`, `llm_knowledge_collection.py`, and the repair helper/migration to Odoo 17/18 requires only keeping `Field._args__` vs `Field.args` compatibility (already handled in `PgVector._get_dimension()`) and `models.Constraint` vs `_sql_constraints` (unchanged in this PR).

---

# MH-1866: Empty & Oversized RAG Chunk Prevention and Surgical Legacy Repair

## Verified Root Cause (December 16, 2026 — `mhmanagement`, DB 26, Model 16 `text-embedding-3-small`)

After MH-1857 recovered 13,885/13,890 chunks (99.96%), five chunks remained unembedded because all five resources used `chunker='default'` (`target_chunk_size=200`, `target_chunk_overlap=20`):

1. **Empty trailing chunks (2 records)** — OpenAI returned `400 - Invalid 'input[1]': input cannot be an empty string`:
   - Chunk `16272` (resource `4897`, `project.task` `2531`): `0` chars / `0` tokens.
   - Chunk `2100` (resource `1516`, `project.task` `704`): `0` chars / `0` tokens.
   - Cause: `_chunk_default()` split via `re.split(r"(?<=[.!?])\s+", self.content)`, emitting a trailing `""` fragment after sentence-ending punctuation + whitespace and persisting it as an empty chunk.
2. **Oversized chunks exceeding 8,192 `cl100k_base` tokens (3 records)** — OpenAI returned `400 - Invalid 'input[...]': maximum input length is 8192 tokens`:
   - Chunk `8879` (resource `3869`, `project.task` `718`): `21,601` chars, **`14,761` `cl100k_base` tokens** (inline `data:image/png;base64,...`).
   - Chunk `1945` (resource `1400`, `project.task` `895`): `37,319` chars, **`12,948` `cl100k_base` tokens** (XML/HTML snippet with `&lt;`/`&nbsp;` entities and no `. ` sentence breaks).
   - Chunk `15351` (resource `4210`, `mh_knowledgebase.article.translation` `266`): `53,357` chars, **`18,277` `cl100k_base` tokens** (footnote list of `[1] https://github.com/...` URLs with no `. ` sentence breaks).
   - Cause: `_chunk_default()` estimated tokens as `len(text) // 4` and never split a single oversized "sentence" or unbroken block.

## Post-Deploy Preflight & Repair Procedure (Do Not Rebuild Collections)

### 1. Upgrade Affected Modules
Upgrade `llm,llm_openai,llm_knowledge,llm_pgvector` (`-u llm,llm_openai,llm_knowledge,llm_pgvector`). No external embedding API calls run synchronously during upgrade.

### 2. Read-Only Preflight Audit
```python
audit = env["llm.knowledge.collection"].pgvector_audit_embeddings()
import pprint
pprint.pprint(audit["totals"])
# Verify: empty_chunks, oversized_chunks, deduplicated_pairs_to_repair, total_false_ready_resources
```

### 3. Dry-Run (Zero DB Writes, Zero Provider Calls)
```python
dry = env["llm.knowledge.collection"].pgvector_repair_embeddings(
    batch_size=50,
    max_chunks=250,
    dry_run=True,
)
pprint.pprint(dry)
```

### 4. Bounded Surgical Repair (Preserves All Valid Vectors & ACLs)
```python
# Run via shell or enable cron `llm_pgvector.ir_cron_llm_pgvector_repair_embeddings`
report = env["llm.knowledge.collection"].pgvector_repair_embeddings(
    batch_size=50,
    max_chunks=250,
    dry_run=False,
)
pprint.pprint({
    k: report[k]
    for k in (
        "empty_chunks_removed",
        "oversized_chunks_repaired",
        "replacement_chunks_created",
        "empty_resources_handled",
        "repaired_pairs",
        "failed_pairs",
        "skipped_pairs",
        "unresolved_pairs",
        "remaining_pairs",
        "remaining_empty_chunks",
        "remaining_oversized_chunks",
        "resources_marked_ready",
    )
})
```
Re-run once more to confirm strict idempotency (`repaired_pairs == 0`, `empty_chunks_removed == 0`, `oversized_chunks_repaired == 0`, `remaining_pairs == 0`).

### 5. Post-Repair Verification for the 5 Known Production Resources
```python
resources = env["llm.resource"].browse([4897, 1516, 3869, 1400, 4210])
for r in resources:
    print(r.id, r.name, "state=", r.state, "outcome=", r.indexing_outcome, "chunks=", len(r.chunk_ids))

audit_after = env["llm.knowledge.collection"].pgvector_audit_embeddings()
assert audit_after["totals"]["empty_chunks"] == 0
assert audit_after["totals"]["oversized_chunks"] == 0
assert audit_after["totals"]["deduplicated_pairs_to_repair"] == 0
assert audit_after["totals"]["total_false_ready_resources"] == 0
```
Expected result:
- Collections `8` (`mokbelhealth`) and `9` (`MH Knowledge Base`) report `empty_chunks == 0`, `oversized_chunks == 0`, `missing_embeddings == 0`, `null_embeddings == 0`, and `vector_count == total_chunks`.
- All 5 resources (`4897`, `1516`, `3869`, `1400`, `4210`) reach `state == 'ready'` and `indexing_outcome == 'ok'` (or `'parsed'` + `'empty_content'` if a resource is genuinely contentless), with all previously valid sibling chunk IDs and vectors untouched.
