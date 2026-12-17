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
            # Add or append to collection_id description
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
        return schema

    def knowledge_retriever_execute(
        self,
        query: str,
        collection_id: int,
        top_k: int = 5,
        top_n: int = 3,
        similarity_cutoff: float = 0.5,
    ) -> dict[str, Any]:
        """
        Retrieve relevant knowledge from the resource database using semantic search.

        Use this tool when you need to:
        - Answer questions that require specific information from the knowledge base
        - Find relevant resources or content based on semantic similarity
        - Access information that may not be in your training data

        The tool returns chunks of text from resources ranked by relevance to your query.

        Parameters:
            query: REQUIRED The search query text used to find relevant information. Be specific and focused in your query to get the most relevant results.
            collection_id: REQUIRED The ID (as a string) of the 'llm.knowledge.collection' record to search within.
            top_k: Maximum number of chunks to retrieve per resource. Higher values return more context from each resource but may include less relevant passages.
            top_n: Maximum number of distinct resources to retrieve results from. Increase this value to get information from more diverse sources.
            similarity_cutoff: Minimum semantic similarity threshold (0.0-1.0) for including results. Higher values (e.g., 0.7) return only highly relevant results.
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

        chunk_model = self.env["llm.knowledge.chunk"]
        secured = chunk_model.llm_secure_semantic_search(
            query=query,
            collection=collection,
            resource_limit=top_n,
            chunks_per_resource=top_k,
            similarity_cutoff=similarity_cutoff,
        )
        result_data = []
        for item in secured["results"]:
            chunk = item["chunk"]
            resource = chunk.sudo().resource_id
            source_model = resource.res_model if resource else None
            source_res_id = resource.res_id if resource else None
            entry = {
                "content": chunk.content,
                "resource_name": resource.name if resource else "",
                "resource_id": resource.id if resource else False,
                "chunk_id": chunk.id,
                "chunk_name": chunk.name,
                "chunk_sequence": chunk.sequence,
                "collection_id": collection.id,
                "collection_name": collection.name,
                "collection_key": getattr(collection.sudo(), "managed_key", False) or False,
                "source_model": source_model or False,
                "source_res_id": source_res_id or False,
                "similarity": round(item["score"], 4),
                "similarity_percentage": f"{int(item['score'] * 100)}%",
            }
            if source_model and source_res_id and source_model in self.env:
                source_cls = self.env[source_model]
                if (
                    not source_cls._abstract
                    and not source_cls._transient
                    and source_cls.check_access_rights("read", raise_exception=False)
                ):
                    source_rec = source_cls.search([("id", "=", source_res_id)], limit=1)
                    if source_rec and hasattr(source_rec, "llm_knowledge_citation_metadata"):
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

        can_read_model = self.env["llm.model"].check_access_rights(
            "read", raise_exception=False
        )
        embedding_model_name = (
            collection.embedding_model_id.name
            if can_read_model and collection.embedding_model_id
            else "Unknown"
        )

        return {
            "query": query,
            "collection": collection.name,
            "collection_id": collection.id,
            "results": result_data,
            "total_chunks": len(result_data),
            "incomplete": secured["incomplete"],
            "examined_candidates": secured["examined_candidates"],
            "embedding_model": embedding_model_name,
        }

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
        # Get max similarity for each resource
        resource_max_similarity = {}
        for resource_id, resource_chunks in chunks_by_doc.items():
            max_similarity = max(chunk.similarity for chunk in resource_chunks)
            resource_max_similarity[resource_id] = max_similarity

        # Sort resources by max similarity
        return sorted(
            resource_max_similarity.keys(),
            key=lambda resource_id: resource_max_similarity[resource_id],
            reverse=True,
        )[:top_n]

    def _process_search_results(self, chunks, top_k, top_n):
        """Process search results to get the top chunks per resource.

        Args:
            chunks: Recordset of resource chunks with similarity scores in context
            top_k: Number of chunks to retrieve per resource
            top_n: Total number of resources to retrieve

        Returns:
            List of dictionaries with chunk data
        """
        # Group chunks by resource
        chunks_by_doc = self._group_chunks_by_resource(chunks)

        # Sort chunks within each resource by similarity
        for resource_id in chunks_by_doc:
            chunks_by_doc[resource_id].sort(
                key=lambda chunk: chunk.similarity, reverse=True
            )
            # Limit to top_k chunks per resource
            chunks_by_doc[resource_id] = chunks_by_doc[resource_id][:top_k]

        # Get top_n resources based on their highest similarity chunk
        top_resources = self._get_top_resources(chunks_by_doc, top_n)

        # Collect selected chunks from top resources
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
