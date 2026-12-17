import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Idempotently reset falsely-ready PGVector resources back to 'chunked'.

    Lightweight upgrade-safe migration:
    - Performs pure SQL only (no synchronous external embedding API calls).
    - Touches ONLY resources in state='ready' belonging to a PGVector collection
      that have 0 chunks or at least one chunk missing a non-null embedding row
      for that collection's embedding_model_id.
    - Preserves all valid existing non-null embeddings, resource/chunk IDs, and ACLs.
    """
    if not version:
        return

    cr.execute(
        """
        SELECT to_regclass('public.llm_resource'),
               to_regclass('public.llm_knowledge_collection'),
               to_regclass('public.llm_knowledge_resource_collection_rel'),
               to_regclass('public.llm_knowledge_chunk'),
               to_regclass('public.llm_knowledge_chunk_embedding'),
               to_regclass('public.llm_store')
        """
    )
    if not all(cr.fetchone()):
        return

    cr.execute(
        """
        WITH affected_resources AS (
            SELECT DISTINCT r.id
            FROM llm_resource r
            JOIN llm_knowledge_resource_collection_rel rel
              ON rel.resource_id = r.id
            JOIN llm_knowledge_collection col
              ON col.id = rel.collection_id
            JOIN llm_store s
              ON s.id = col.store_id
            WHERE r.state = 'ready'
              AND col.active IS TRUE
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
                      FROM llm_knowledge_chunk c
                      LEFT JOIN llm_knowledge_chunk_embedding e
                        ON e.chunk_id = c.id
                       AND e.embedding_model_id = col.embedding_model_id
                       AND e.embedding IS NOT NULL
                      WHERE c.resource_id = r.id
                        AND e.id IS NULL
                  )
              )
        )
        UPDATE llm_resource r
        SET state = 'chunked'
        FROM affected_resources ar
        WHERE r.id = ar.id
        RETURNING r.id
        """
    )
    reset_ids = [row[0] for row in cr.fetchall()]
    _logger.info(
        "llm_pgvector 17.0.1.4.0 post-migrate: reset %d falsely-ready PGVector "
        "resource(s) to 'chunked' for bounded repair.",
        len(reset_ids),
    )
