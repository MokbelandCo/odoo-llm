import logging
from typing import Any

from odoo import api, models

_logger = logging.getLogger(__name__)


class LLMToolKnowledgeRetriever(models.Model):
    _inherit = "llm.tool"

    @api.model
    def _get_available_implementations(self):
        implementations = super()._get_available_implementations()
        return implementations + [("knowledge_retriever", "Knowledge Retriever")]

    @api.model
    def _get_available_collections(self):
        """Retrieve a list of available resource collections.

        Returns:
            list: List of tuples with collection_id and name
        """
        values = self.env["llm.knowledge.collection"].llm_discover(limit=100)
        return [(str(value["id"]), value["name"]) for value in values]

    def get_input_schema(self):
        schema = super().get_input_schema()
        if self.implementation == "knowledge_retriever":
            available_collections = self._get_available_collections()
            collections_description = (
                ", ".join(
                    [
                        f"'{name}' (ID: {collection_id})"
                        for collection_id, name in available_collections
                    ]
                )
                if available_collections
                else "None"
            )
            if "properties" in schema and "collection_id" in schema["properties"]:
                existing_desc = schema["properties"]["collection_id"].get(
                    "description", ""
                )
                if existing_desc:
                    schema["properties"]["collection_id"]["description"] = (
                        f"{existing_desc}. Available collections: {collections_description}"
                    )
                else:
                    schema["properties"]["collection_id"]["description"] = (
                        f"The ID of the knowledge collection to search. Available collections: {collections_description}"
                    )
            required = list(schema.get("required") or [])
            if "collection_id" not in required:
                required.append("collection_id")
            if "query" in required:
                required.remove("query")
            schema["required"] = required
        return schema

    def knowledge_retriever_execute(
        self,
        query: str | None = None,
        collection_id: int | None = None,
        top_k: int = 5,
        top_n: int = 3,
        similarity_cutoff: float = 0.5,
        keywords: list[str] | None = None,
        domain: list | None = None,
    ) -> dict[str, Any]:
        """
        Retrieve relevant knowledge from a collection using keyword, semantic, or hybrid search.

        Choose the search mode by supplying arguments:
        - keywords only: exact/lexical match for product names, codes, identifiers, or known titles (no embeddings required).
        - query only: semantic vector search for conceptual or natural-language questions.
        - both keywords and query: hybrid search returning the merged union; exact title/identifier matches are retained regardless of similarity_cutoff.
        - domain: optional validated Odoo-style metadata filter list (e.g. [["resource_id", "=", 42]] or source-specific fields), AND-combined with authorization.

        Parameters:
            query: Optional natural-language semantic search query.
            collection_id: REQUIRED ID of the 'llm.knowledge.collection' record to search within.
            top_k: Maximum number of chunks to retrieve per resource (1-20).
            top_n: Maximum number of distinct resources to retrieve (1-100).
            similarity_cutoff: Minimum semantic similarity threshold (0.0-1.0) applied to the semantic branch only.
            keywords: Optional list of exact terms/phrases/codes/titles for lexical matching (matches any by default).
            domain: Optional validated JSON Odoo-style domain list to filter allowed resource or source metadata.
        """
        _logger.info(
            "Executing Knowledge Retriever for collection_id=%s, top_k=%s, top_n=%s, similarity_cutoff=%s",
            collection_id,
            top_k,
            top_n,
            similarity_cutoff,
        )
        collection = None
        if collection_id:
            try:
                parsed_id = int(collection_id)
            except (TypeError, ValueError):
                parsed_id = 0
            if parsed_id > 0:
                collection = self.env["llm.knowledge.collection"].browse(parsed_id)

        if not collection:
            raise ValueError("Collection not found")

        search_service = self.env["llm.knowledge.search.service"]
        secured = search_service.search_collection(
            collection=collection,
            query=query,
            keywords=keywords,
            domain=domain,
            resource_limit=top_n,
            chunks_per_resource=top_k,
            similarity_cutoff=similarity_cutoff,
        )
        result_data = []
        for item in secured["results"]:
            chunk = item["chunk"]
            resource = item["resource"].sudo() if item.get("resource") else (
                chunk.sudo().resource_id if chunk else None
            )
            source_model = resource.res_model if resource else None
            source_res_id = resource.res_id if resource else None
            sem_score = item.get("semantic_score")
            entry = {
                "content": item.get("content") or (chunk.content if chunk else ""),
                "resource_name": resource.name if resource else "",
                "resource_id": resource.id if resource else False,
                "chunk_id": chunk.id if chunk else False,
                "chunk_name": chunk.name if chunk else (resource.name if resource else ""),
                "chunk_sequence": chunk.sequence if chunk else 0,
                "collection_id": collection.id,
                "collection_name": collection.name,
                "collection_key": getattr(collection.sudo(), "managed_key", False) or False,
                "source_model": source_model or False,
                "source_res_id": source_res_id or False,
                "similarity": round(sem_score, 4) if sem_score is not None else None,
                "match_type": item.get("match_type"),
                "matched_keywords": item.get("matched_keywords", []),
                "keyword_rank": item.get("keyword_rank"),
                "semantic_score": round(sem_score, 4) if sem_score is not None else None,
                "fusion_score": item.get("fusion_score"),
            }
            if sem_score is not None:
                entry["similarity_percentage"] = f"{int(sem_score * 100)}%"
            if source_model and source_res_id and source_model in self.env:
                source_cls = self.env[source_model]
                if (
                    not source_cls._abstract
                    and not source_cls._transient
                    and source_cls.has_access("read")
                ):
                    source_rec = (
                        source_cls.browse(source_res_id)
                        .exists()
                        ._filtered_access("read")
                    )
                    if source_rec and hasattr(
                        source_rec, "llm_knowledge_citation_metadata"
                    ):
                        try:
                            meta = source_rec.llm_knowledge_citation_metadata() or {}
                        except Exception:
                            meta = {}
                        for key in (
                            "article_id",
                            "version_id",
                            "version_name",
                            "lang",
                            "title",
                            "url",
                            "canonical_key",
                        ):
                            if meta.get(key) is not None:
                                entry[key] = meta[key]
            result_data.append(entry)

        can_read_model = self.env["llm.model"].has_access("read")
        embedding_model_name = (
            collection.embedding_model_id.name
            if can_read_model and collection.embedding_model_id
            else "Unknown"
        )

        payload = {
            "query": query or "",
            "keywords": search_service._normalize_keywords(keywords),
            "search_mode": secured["search_mode"],
            "collection": collection.name,
            "collection_id": collection.id,
            "results": result_data,
            "total_chunks": len(result_data),
            "incomplete": secured["incomplete"],
            "examined_candidates": secured["examined_candidates"],
            "embedding_model": embedding_model_name,
            "status": secured["status"],
            "degraded": secured["degraded"],
        }
        if secured.get("semantic_error"):
            payload["semantic_error"] = secured["semantic_error"]
        return payload

    def _group_chunks_by_resource(self, chunks):
        """Group chunks by their parent resource."""
        chunks_by_doc = {}
        for chunk in chunks:
            doc_id = chunk.resource_id.id
            if doc_id not in chunks_by_doc:
                chunks_by_doc[doc_id] = []
            chunks_by_doc[doc_id].append(chunk)

        return chunks_by_doc

    def _get_top_resources(self, chunks_by_doc, top_n):
        """Get the top N resources based on their highest similarity chunk."""
        resource_max_similarity = {}
        for resource_id, resource_chunks in chunks_by_doc.items():
            max_similarity = max(chunk.similarity for chunk in resource_chunks)
            resource_max_similarity[resource_id] = max_similarity

        return sorted(
            resource_max_similarity.keys(),
            key=lambda resource_id: resource_max_similarity[resource_id],
            reverse=True,
        )[:top_n]

    def _process_search_results(self, chunks, top_k, top_n):
        """Process search results to get the top chunks per resource."""
        chunks_by_doc = self._group_chunks_by_resource(chunks)

        for resource_id in chunks_by_doc:
            chunks_by_doc[resource_id].sort(
                key=lambda chunk: chunk.similarity, reverse=True
            )
            chunks_by_doc[resource_id] = chunks_by_doc[resource_id][:top_k]

        top_resources = self._get_top_resources(chunks_by_doc, top_n)

        result_data = []
        for resource_id in top_resources:
            for chunk in chunks_by_doc[resource_id]:
                result_data.append(
                    {
                        "content": chunk.content,
                        "resource_name": chunk.resource_id.name,
                        "resource_id": chunk.resource_id.id,
                        "chunk_id": chunk.id,
                        "chunk_name": chunk.name,
                        "similarity": round(chunk.similarity, 4),
                        "similarity_percentage": f"{int(chunk.similarity * 100)}%",
                    }
                )

        return result_data
