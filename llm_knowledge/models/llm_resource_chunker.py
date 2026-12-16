import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.llm.utils.embedding_limits import (
    DEFAULT_FALLBACK_MAX_INPUT_TOKENS,
    DEFAULT_FALLBACK_SAFE_INPUT_TOKENS,
    conservative_token_count,
)

from ..utils.chunking import normalize_chunk_text, split_text_to_token_bounds

_logger = logging.getLogger(__name__)

# Define default values as constants
DEFAULT_CHUNK_SIZE = 200
DEFAULT_CHUNK_OVERLAP = 20


class LLMKnowledgeChunker(models.Model):
    _inherit = "llm.resource"

    # Chunking configuration fields
    chunker = fields.Selection(
        selection="_get_available_chunkers",
        string="Chunker",
        default="default",
        required=True,
        help="Method used to chunk resource content",
        tracking=True,
    )
    target_chunk_size = fields.Integer(
        string="Target Chunk Size",
        default=200,
        required=True,
        help="Target size of chunks in tokens",
        tracking=True,
    )
    target_chunk_overlap = fields.Integer(
        string="Chunk Overlap",
        default=20,
        required=True,
        help="Number of tokens to overlap between chunks",
        tracking=True,
    )

    chunk_ids = fields.One2many(
        "llm.knowledge.chunk",
        "resource_id",
        string="Chunks",
    )
    chunk_count = fields.Integer(
        string="Chunk Count",
        compute="_compute_chunk_count",
        store=True,
    )

    @api.model
    def _get_available_chunkers(self):
        """Get all available chunker methods"""
        return [("default", "Default Chunker")]

    @api.depends("chunk_ids")
    def _compute_chunk_count(self):
        for record in self:
            record.chunk_count = len(record.chunk_ids)

    def action_view_chunks(self):
        """Open a view with all chunks for this resource"""
        self.ensure_one()
        return {
            "name": _("Resource Chunks"),
            "view_mode": "list,form",
            "res_model": "llm.knowledge.chunk",
            "domain": [("resource_id", "=", self.id)],
            "type": "ir.actions.act_window",
            "context": {"default_resource_id": self.id},
        }

    def _get_effective_embedding_limits(self, embedding_models=None):
        """Return ``(safe_limit, max_limit, strictest_model)`` across required embedding models.

        When a resource belongs to multiple collections with different embedding models,
        the strictest (minimum) token bound applies so every emitted chunk is valid for
        every required model.
        """
        self.ensure_one()
        models_rs = (
            embedding_models
            if embedding_models is not None
            else self.collection_ids.sudo().mapped("embedding_model_id")
        )
        if not models_rs:
            return (
                DEFAULT_FALLBACK_SAFE_INPUT_TOKENS,
                DEFAULT_FALLBACK_MAX_INPUT_TOKENS,
                self.env["llm.model"],
            )

        strictest_safe = None
        strictest_max = None
        strictest_model = self.env["llm.model"]
        for emb_model in models_rs:
            limits = emb_model.get_embedding_limits()
            model_max = limits["max_input_tokens"]
            model_safe = limits["safe_input_tokens"]
            if strictest_safe is None or model_safe < strictest_safe:
                strictest_safe = model_safe
                strictest_max = model_max
                strictest_model = emb_model
            elif model_max < strictest_max:
                strictest_max = model_max

        return (
            strictest_safe or DEFAULT_FALLBACK_SAFE_INPUT_TOKENS,
            strictest_max or DEFAULT_FALLBACK_MAX_INPUT_TOKENS,
            strictest_model,
        )

    def _split_content_to_chunks(
        self,
        text,
        target_chunk_size=None,
        target_chunk_overlap=None,
        embedding_models=None,
    ):
        """Split ``text`` into nonempty, model-bounded chunks using the strictest model limits."""
        self.ensure_one()
        safe_limit, _max_limit, strictest_model = self._get_effective_embedding_limits(
            embedding_models=embedding_models
        )
        models_rs = (
            embedding_models
            if embedding_models is not None
            else self.collection_ids.sudo().mapped("embedding_model_id")
        )

        if models_rs and len(models_rs) > 1:
            # Conservative max across all required models' tokenizers so no model is exceeded
            token_counter = lambda s: max(  # noqa: E731
                m.count_embedding_tokens(s) for m in models_rs
            )
        elif strictest_model:
            token_counter = strictest_model.count_embedding_tokens
        else:
            token_counter = conservative_token_count

        target_size = (
            self.target_chunk_size if target_chunk_size is None else target_chunk_size
        )
        overlap = (
            self.target_chunk_overlap
            if target_chunk_overlap is None
            else target_chunk_overlap
        )
        return split_text_to_token_bounds(
            text,
            target_tokens=target_size,
            max_tokens=safe_limit,
            overlap_tokens=overlap,
            token_counter=token_counter,
        )

    def _mark_empty_content_outcome(self, reason="No meaningful indexable content"):
        """Explicitly record a genuinely contentless resource without creating empty chunks."""
        self.ensure_one()
        if self.chunk_ids:
            self.chunk_ids.unlink()
        self.write(
            {
                "state": "parsed",
                "indexing_outcome": "empty_content",
                "indexing_outcome_reason": reason,
            }
        )
        self._post_styled_message(
            _(
                "Skipped chunking: %s (0 chunks created; no vectors required)."
            )
            % reason,
            "info",
        )
        return False

    def chunk(self):
        """Split the document into nonempty, token-bounded chunks"""
        parsed_candidates = self.env["llm.resource"]
        for resource in self:
            if resource.state != "parsed":
                _logger.warning(
                    "Resource %s must be in parsed state to create chunks", resource.id
                )
                continue
            parsed_candidates |= resource

        if not parsed_candidates:
            return False

        # Lock only parsed resources and process the successfully locked ones
        resources = parsed_candidates._lock()
        if not resources:
            return False

        try:
            # Process each resource
            for resource in resources:
                try:
                    # Explicitly handle genuinely contentless resources (not an error)
                    if not normalize_chunk_text(resource.content):
                        resource._mark_empty_content_outcome()
                        continue

                    # Use appropriate chunker based on selection
                    success = False
                    if resource.chunker == "default":
                        success = resource._chunk_default()
                    else:
                        _logger.warning(
                            "Unknown chunker %s, falling back to default",
                            resource.chunker,
                        )
                        success = resource._chunk_default()

                    if success:
                        # Mark as chunked
                        resource.write(
                            {
                                "state": "chunked",
                                "indexing_outcome": "pending",
                                "indexing_outcome_reason": False,
                            }
                        )
                    else:
                        resource._mark_empty_content_outcome(
                            "Chunker produced no meaningful text"
                        )

                except Exception as e:
                    resource.write(
                        {
                            "indexing_outcome": "error",
                            "indexing_outcome_reason": type(e).__name__,
                        }
                    )
                    resource._post_styled_message(
                        f"Error chunking resource: {str(e)}", "error"
                    )
                    resource._unlock()

            # Unlock all successfully processed resources
            resources._unlock()
            return True

        except Exception as e:
            resources._unlock()
            raise UserError(_("Error in batch chunking: %s") % str(e)) from e

    def _chunk_default(self):
        """Default implementation for splitting document into nonempty, token-bounded chunks."""
        self.ensure_one()

        normalized = normalize_chunk_text(self.content)
        if not normalized:
            return False

        # Delete existing chunks
        self.chunk_ids.unlink()

        safe_limit, _max_limit, _strictest_model = (
            self._get_effective_embedding_limits()
        )
        effective_target = min(self.target_chunk_size or DEFAULT_CHUNK_SIZE, safe_limit)
        effective_overlap = min(
            self.target_chunk_overlap or 0, effective_target // 2
        )

        chunk_texts = self._split_content_to_chunks(normalized)
        if not chunk_texts:
            return False

        vals_list = [
            {
                "resource_id": self.id,
                "sequence": seq,
                "content": chunk_text,
            }
            for seq, chunk_text in enumerate(chunk_texts, start=1)
        ]
        chunks = self.env["llm.knowledge.chunk"].create(vals_list)

        # Post success message
        self._post_styled_message(
            f"Created {len(chunks)} chunks (effective target: {effective_target} tokens, overlap: {effective_overlap})",
            "success",
        )

        return len(chunks) > 0

    def action_reset_chunk_settings(self):
        """Reset chunk settings to system defaults"""

        # Reset all selected resources to default values
        self.write(
            {
                "target_chunk_size": DEFAULT_CHUNK_SIZE,
                "target_chunk_overlap": DEFAULT_CHUNK_OVERLAP,
                "chunker": "default",
            }
        )

        # Return action to reload the form view
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id if len(self) == 1 else False,
            "view_mode": "form" if len(self) == 1 else "list,form",
            "target": "current",
        }
