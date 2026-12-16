import logging

from pgvector.psycopg2 import register_vector

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..fields import format_vector_for_db, validate_and_normalize_vector

_logger = logging.getLogger(__name__)

_ALLOWED_QUERY_OPERATORS = {"<=>", "<->", "<#>"}


class LLMStorePgVector(models.Model):
    _inherit = "llm.store"
    _description = "PgVector Store Implementation"

    @api.model
    def _get_available_services(self):
        services = super()._get_available_services()
        return services + [("pgvector", "PGVector")]

    # PgVector specific configuration options
    pgvector_index_method = fields.Selection(
        [
            ("ivfflat", "IVFFlat (faster search)"),
            ("hnsw", "HNSW (balanced)"),
        ],
        string="Index Method",
        default="ivfflat",
        help="The index method to use for vector search",
    )

    # -------------------------------------------------------------------------
    # Store Interface Implementation
    # -------------------------------------------------------------------------

    # Add the specific sanitization method for pgvector compatibility
    def pgvector_sanitize_collection_name(self, name):
        """Sanitize a collection name for pgvector (uses default)."""
        # Although pgvector doesn't use collection names directly,
        # no-op for now
        return name

    def pgvector_collection_exists(self, collection_id):
        """Check if a collection exists - for pgvector, collections always 'exist'"""
        self.ensure_one()

        # For pgvector, we always return True as we're using the existing Odoo tables
        # and not creating separate collections
        return True

    def pgvector_create_collection(
        self, collection_id, dimension=None, metadata=None, **kwargs
    ):
        """Create a collection - for pgvector, this is a no-op"""
        self.ensure_one()

        # For pgvector, creating a collection is essentially a no-op
        # since we're using the existing Odoo tables
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists():
            _logger.warning(f"Collection {collection_id} does not exist")
            return False

        # But we might want to create the index for the embedding model
        if collection.embedding_model_id:
            self._create_vector_index(collection.embedding_model_id.id)

        return True

    def pgvector_delete_collection(self, collection_id):
        """Delete a collection - for pgvector, we just drop indexes"""
        self.ensure_one()

        # For pgvector, deleting a collection just means dropping its indexes
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists():
            return True

        # Get embedding model ID
        embedding_model_id = (
            collection.embedding_model_id.id if collection.embedding_model_id else False
        )
        if not embedding_model_id:
            return True  # Nothing to delete if no embedding model

        # Drop any vector indexes for this embedding model
        self._drop_vector_index(embedding_model_id)

        # Find chunks that belong to this collection
        chunks = self.env["llm.knowledge.chunk"].search(
            [("collection_ids", "in", [collection_id])]
        )

        # Identify chunks that don't belong to other collections with the same embedding model
        chunks_to_delete = []
        for chunk in chunks:
            other_collections = chunk.collection_ids - collection
            if not any(
                c.embedding_model_id.id == embedding_model_id for c in other_collections
            ):
                chunks_to_delete.append(chunk.id)

        # Delete embeddings in a batch
        if chunks_to_delete:
            self.env["llm.knowledge.chunk.embedding"].search(
                [
                    ("chunk_id", "in", chunks_to_delete),
                    ("embedding_model_id", "=", embedding_model_id),
                ]
            ).unlink()

        return True

    def _get_expected_model_dimension(
        self, embedding_model_id, collection=None, exclude_chunk_ids=None
    ):
        """Determine expected vector dimension from collection config and stored DB rows."""
        configured_dim = (
            int(collection.dimension)
            if collection and collection.dimension and collection.dimension > 0
            else None
        )
        cr = self.env.cr
        if exclude_chunk_ids:
            cr.execute(
                """
                SELECT vector_dims(embedding)
                FROM llm_knowledge_chunk_embedding
                WHERE embedding_model_id = %s
                  AND embedding IS NOT NULL
                  AND chunk_id NOT IN %s
                LIMIT 1
                """,
                (embedding_model_id, tuple(exclude_chunk_ids)),
            )
        else:
            cr.execute(
                """
                SELECT vector_dims(embedding)
                FROM llm_knowledge_chunk_embedding
                WHERE embedding_model_id = %s
                  AND embedding IS NOT NULL
                LIMIT 1
                """,
                (embedding_model_id,),
            )
        row = cr.fetchone()
        existing_dim = int(row[0]) if row and row[0] else None

        if configured_dim and existing_dim and configured_dim != existing_dim:
            raise UserError(
                _(
                    "Configured collection dimension (%d) does not match existing "
                    "stored embeddings (%d) for embedding model %d."
                )
                % (configured_dim, existing_dim, embedding_model_id)
            )
        return configured_dim or existing_dim

    def _validate_pgvector_batch(
        self, collection, ids, vectors, expected_dimension=None
    ):
        """Validate chunk IDs and vector payload before any DB mutation."""
        if not ids or not isinstance(ids, (list, tuple)):
            raise UserError(_("Must provide a non-empty list of chunk IDs."))
        if vectors is None or not isinstance(vectors, (list, tuple)):
            raise UserError(_("Must provide a non-empty list of vectors."))
        if len(ids) != len(vectors):
            raise UserError(
                _(
                    "Vector count mismatch: received %d vectors for %d chunk IDs."
                )
                % (len(vectors), len(ids))
            )

        normalized_ids = []
        seen_ids = set()
        for raw_id in ids:
            if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
                raise UserError(_("Invalid chunk ID provided for vector insertion."))
            if raw_id in seen_ids:
                raise UserError(
                    _("Duplicate chunk ID %d in vector insertion batch.") % raw_id
                )
            seen_ids.add(raw_id)
            normalized_ids.append(raw_id)

        existing_chunks = (
            self.env["llm.knowledge.chunk"].sudo().browse(normalized_ids).exists()
        )
        if len(existing_chunks) != len(normalized_ids):
            missing_count = len(normalized_ids) - len(existing_chunks)
            raise UserError(
                _(
                    "Cannot insert embeddings: %d target chunk(s) do not exist."
                )
                % missing_count
            )

        batch_dim = expected_dimension
        normalized_vectors = []
        for idx, vector in enumerate(vectors):
            try:
                floats = validate_and_normalize_vector(
                    vector, expected_dimension=batch_dim, allow_none=False
                )
            except ValueError as exc:
                raise UserError(
                    _(
                        "Invalid vector for chunk %d (batch index %d) in collection %d: %s"
                    )
                    % (normalized_ids[idx], idx, collection.id, str(exc))
                ) from exc
            if batch_dim is None:
                batch_dim = len(floats)
            normalized_vectors.append(floats)

        return normalized_ids, normalized_vectors, batch_dim

    def pgvector_insert_vectors(
        self, collection_id, vectors, metadata=None, ids=None, **kwargs
    ):
        """Atomically replace, insert, and verify non-null vectors in PGVector.

        Returns:
            list[int]: The persisted chunk IDs on verified success.
        """
        self.ensure_one()

        collection = (
            self.env["llm.knowledge.collection"].sudo().browse(collection_id)
        )
        if not collection.exists() or not collection.embedding_model_id:
            raise UserError(
                _(
                    "Collection %s does not exist or has no embedding model configured."
                )
                % collection_id
            )

        embedding_model_id = collection.embedding_model_id.id
        expected_dim = self._get_expected_model_dimension(
            embedding_model_id,
            collection=collection,
            exclude_chunk_ids=list(ids) if isinstance(ids, (list, tuple)) and ids else None,
        )
        normalized_ids, normalized_vectors, batch_dim = self._validate_pgvector_batch(
            collection, ids, vectors, expected_dimension=expected_dim
        )

        vals_list = [
            {
                "chunk_id": chunk_id,
                "embedding_model_id": embedding_model_id,
                "embedding": vector,
            }
            for chunk_id, vector in zip(normalized_ids, normalized_vectors, strict=True)
        ]

        embedding_model_env = self.env["llm.knowledge.chunk.embedding"].sudo()
        with self.env.cr.savepoint():
            embedding_model_env.search(
                [
                    ("chunk_id", "in", normalized_ids),
                    ("embedding_model_id", "=", embedding_model_id),
                ]
            ).unlink()

            created = embedding_model_env.create(vals_list)
            created.flush_recordset(["chunk_id", "embedding_model_id", "embedding"])

            self.env.cr.execute(
                """
                SELECT chunk_id, vector_dims(embedding)
                FROM llm_knowledge_chunk_embedding
                WHERE chunk_id IN %s
                  AND embedding_model_id = %s
                  AND embedding IS NOT NULL
                """,
                (tuple(normalized_ids), embedding_model_id),
            )
            persisted = dict(self.env.cr.fetchall())
            missing_ids = [cid for cid in normalized_ids if cid not in persisted]
            wrong_dim_ids = [
                cid for cid, dim in persisted.items() if dim != batch_dim
            ]
            if missing_ids or wrong_dim_ids:
                raise UserError(
                    _(
                        "PGVector post-persistence verification failed for collection %d "
                        "(model %d): missing_or_null=%d, dimension_mismatch=%d."
                    )
                    % (
                        collection.id,
                        embedding_model_id,
                        len(missing_ids),
                        len(wrong_dim_ids),
                    )
                )

        if not collection.dimension:
            collection.write({"dimension": batch_dim})

        # Index creation is separated from vector persistence so an index error
        # never rolls back valid persisted vectors.
        index_ok = self._create_vector_index(
            embedding_model_id, dimensions=batch_dim
        )
        if not index_ok:
            _logger.warning(
                "PGVector vectors persisted for collection %s (model %s, %d chunks), "
                "but vector index creation failed; queries will fall back to sequential scan.",
                collection.id,
                embedding_model_id,
                len(normalized_ids),
            )

        return list(normalized_ids)

    def pgvector_delete_vectors(self, collection_id, ids, **kwargs):
        """Delete vectors (embeddings) for specified chunk IDs"""
        self.ensure_one()

        if ids is None:
            return False

        # Get the collection to determine the embedding model
        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists() or not collection.embedding_model_id:
            return False

        embedding_model_id = collection.embedding_model_id.id
        chunks = self.env["llm.knowledge.chunk"].browse(ids)

        # Get all chunks that don't belong to any other collection with the same embedding model
        chunks_to_delete = []
        for chunk in chunks:
            # Find if this chunk belongs to other collections with the same embedding model
            other_collections = chunk.collection_ids - collection
            if not any(
                c.embedding_model_id.id == embedding_model_id for c in other_collections
            ):
                chunks_to_delete.append(chunk.id)

        # Delete embeddings in a batch if there are any to delete
        if chunks_to_delete:
            self.env["llm.knowledge.chunk.embedding"].search(
                [
                    ("chunk_id", "in", chunks_to_delete),
                    ("embedding_model_id", "=", embedding_model_id),
                ]
            ).unlink()

        return True

    def pgvector_search_vectors(
        self,
        collection_id,
        query_vector,
        limit=10,
        filter=None,
        offset=0,
        query_operator="<=>",
        min_similarity=0.5,
    ):
        """
        Search for similar vectors in the collection

        Returns:
            list of dicts with 'id', 'score', and 'metadata'
        """
        self.ensure_one()

        collection = self.env["llm.knowledge.collection"].browse(collection_id)
        if not collection.exists() or not collection.embedding_model_id:
            return []

        if query_operator not in _ALLOWED_QUERY_OPERATORS:
            raise UserError(
                _("Unsupported PGVector query operator: %s") % query_operator
            )

        embedding_model_id = collection.embedding_model_id.id

        # Format the query vector using pgvector's public Vector API
        register_vector(self.env.cr._cnx)
        try:
            vector_str = format_vector_for_db(query_vector, allow_none=False)
        except ValueError as exc:
            raise UserError(
                _("Invalid query vector for collection %s: %s")
                % (collection_id, str(exc))
            ) from exc

        # Build the query with proper index hints
        index_name = self._get_index_name(
            "llm_knowledge_chunk_embedding", embedding_model_id
        )
        index_hint = f"/*+ IndexScan(llm_knowledge_chunk_embedding {index_name}) */"

        # Execute the query to find similar vectors
        # Join to llm_knowledge_chunk_embedding instead of directly using chunks
        query = f"""
            WITH query_vector AS (
                SELECT %s::vector AS vec
            )
            SELECT {index_hint} e.chunk_id, 1 - (e.embedding {query_operator} query_vector.vec) as score
            FROM llm_knowledge_chunk_embedding e
            JOIN llm_knowledge_chunk c ON e.chunk_id = c.id
            JOIN llm_knowledge_resource_collection_rel rel ON c.resource_id = rel.resource_id
            CROSS JOIN query_vector
            WHERE rel.collection_id = %s
            AND e.embedding_model_id = %s
            AND e.embedding IS NOT NULL
            AND (1 - (e.embedding {query_operator} query_vector.vec)) >= %s
            ORDER BY score DESC, e.chunk_id ASC
            LIMIT %s
            OFFSET %s
        """

        self.env.cr.execute(
            query,
            (
                vector_str,
                collection_id,
                embedding_model_id,
                min_similarity,
                limit,
                offset,
            ),
        )
        results = self.env.cr.fetchall()

        # Format results with chunk IDs as the main identifiers
        formatted_results = []
        for chunk_id, score in results:
            formatted_results.append(
                {
                    "id": chunk_id,
                    "score": score,
                    "metadata": {},  # We don't store additional metadata currently
                }
            )

        return formatted_results

    # -------------------------------------------------------------------------
    # Vector Index Management
    # -------------------------------------------------------------------------

    def _get_index_name(self, table_name, embedding_model_id):
        """Generate a consistent index name based on table and embedding model"""
        return f"{table_name}_emb_model_{embedding_model_id}_idx"

    def _create_vector_index(self, embedding_model_id, dimensions=None, force=False):
        """Create a vector index for the specified embedding model.

        Every DDL statement runs inside its own savepoint so an index creation
        failure never aborts the caller's transaction or rolls back persisted
        vectors.
        """
        self.ensure_one()

        cr = self.env.cr
        table_name = "llm_knowledge_chunk_embedding"

        # Register vector with this cursor
        register_vector(cr._cnx)

        # Generate index name
        index_name = self._get_index_name(table_name, embedding_model_id)

        # Check if index already exists before trying to infer dimensions
        if force:
            with cr.savepoint():
                cr.execute(f"DROP INDEX IF EXISTS {index_name}")
        else:
            cr.execute(
                """
                    SELECT 1 FROM pg_indexes
                    WHERE indexname = %s
                """,
                (index_name,),
            )
            if cr.fetchone():
                _logger.debug(
                    "Index %s already exists, skipping creation", index_name
                )
                return True

        # Infer dimensions from stored non-null embeddings first, falling back to provider
        if not dimensions and embedding_model_id:
            cr.execute(
                """
                SELECT vector_dims(embedding)
                FROM llm_knowledge_chunk_embedding
                WHERE embedding_model_id = %s
                  AND embedding IS NOT NULL
                LIMIT 1
                """,
                (embedding_model_id,),
            )
            row = cr.fetchone()
            if row and row[0]:
                dimensions = int(row[0])
            else:
                embedding_model = self.env["llm.model"].browse(embedding_model_id)
                if embedding_model.exists():
                    try:
                        sample_embedding = embedding_model.embedding("dimension_probe")[0]
                        dimensions = (
                            len(sample_embedding) if sample_embedding else None
                        )
                    except Exception as exc:
                        _logger.warning(
                            "Could not infer dimensions from model %s for index %s: %s",
                            embedding_model_id,
                            index_name,
                            exc,
                        )
                        return False

        # Determine the dimension specification
        dim_spec = f"({dimensions})" if dimensions else ""

        # Determine index method
        index_method = self.pgvector_index_method or "ivfflat"

        def _execute_index_ddl(method):
            with cr.savepoint():
                cr.execute(
                    f"""
                    CREATE INDEX {index_name} ON {table_name}
                    USING {method}((embedding::vector{dim_spec}) vector_cosine_ops)
                    WHERE embedding_model_id = %s AND embedding IS NOT NULL
                    """,
                    (embedding_model_id,),
                )

        try:
            if index_method == "hnsw":
                try:
                    _execute_index_ddl("hnsw")
                except Exception as exc:
                    _logger.warning(
                        "HNSW index creation failed for %s, falling back to IVFFlat: %s",
                        index_name,
                        exc,
                    )
                    _execute_index_ddl("ivfflat")
            else:
                _execute_index_ddl("ivfflat")

            _logger.info(
                "Created vector index %s for embedding model %s",
                index_name,
                embedding_model_id,
            )
            return True
        except Exception as exc:
            _logger.error(
                "Error creating vector index %s (vector persistence unaffected): %s",
                index_name,
                exc,
            )
            return False

    def _drop_vector_index(self, embedding_model_id=None):
        """Drop vector index for the specified embedding model"""
        self.ensure_one()
        table_name = "llm_knowledge_chunk_embedding"

        if embedding_model_id:
            # Drop specific index for this model
            index_name = self._get_index_name(table_name, embedding_model_id)
            self.env.cr.execute(f"DROP INDEX IF EXISTS {index_name}")
            _logger.info(f"Dropped vector index {index_name}")
        else:
            # Try to find all indexes for this table
            query = """
                SELECT indexname FROM pg_indexes
                WHERE tablename = %s
            """
            self.env.cr.execute(query, (table_name,))
            indexes = self.env.cr.fetchall()

            # Drop each embedding model index
            for index in indexes:
                if "emb_model_" in index[0]:
                    self.env.cr.execute(f"DROP INDEX IF EXISTS {index[0]}")
                    _logger.info(f"Dropped vector index {index[0]}")

        return True
