"""Shared extensible keyword, semantic, and hybrid knowledge search service."""

import logging
import re

from odoo import _, api, models
from odoo.exceptions import ValidationError

try:
    # Odoo 18+. Odoo 17 combines domains with expression.AND / expression.OR.
    from odoo.fields import Domain
except ImportError:
    from odoo.osv import expression

    class Domain:
        """Odoo 17 stand-in for the ``odoo.fields.Domain`` helpers this service calls."""

        @staticmethod
        def AND(domains):
            return expression.AND(domains)

        @staticmethod
        def OR(domains):
            return expression.OR(domains)

_logger = logging.getLogger(__name__)

MAX_KEYWORDS = 20
MAX_KEYWORD_LENGTH = 200
MAX_DOMAIN_CLAUSES = 25
MAX_IN_VALUES = 200
MAX_LEXICAL_CANDIDATES = 250
RRF_K = 60.0

DEFAULT_RESOURCE_DOMAIN_SCHEMA = {
    "resource_id": {
        "field": "id",
        "chunk_field": "resource_id",
        "type": "int",
        "operators": {"=", "!=", "in", "not in"},
    },
    "resource_name": {
        "field": "name",
        "chunk_field": "resource_id.name",
        "type": "char",
        "operators": {"=", "!=", "ilike", "not ilike"},
    },
    "source_model": {
        "field": "res_model",
        "chunk_field": "resource_id.res_model",
        "type": "char",
        "operators": {"=", "!=", "in", "not in"},
    },
    "source_res_id": {
        "field": "res_id",
        "chunk_field": "resource_id.res_id",
        "type": "int",
        "operators": {"=", "!=", "in", "not in"},
    },
}


class LLMKnowledgeSearchService(models.AbstractModel):
    """Extensible knowledge search service supporting lexical, semantic, and hybrid modes.

    Source models can opt into richer lexical matching and safe structured metadata
    filtering without modifying this engine by implementing:
    - ``llm_knowledge_search_config(security_scope="default")`` returning a dict with:
        - ``title_fields``: list of field names for high-priority title/identifier matching
        - ``body_fields``: list of field names for body/content matching
        - ``domain_schema``: dict mapping allowed public metadata names to field specs
        - ``convert_domain_term`` (optional callable): ``(field, op, value) -> domain term``
        - ``extract_lexical_excerpt`` (optional callable): ``(record, keywords, max_length) -> str``
    """

    _name = "llm.knowledge.search.service"
    _description = "Shared Knowledge Search Service"

    @api.model
    def _normalize_query(self, query):
        if query is None:
            return ""
        if not isinstance(query, str):
            raise ValidationError(_("Search query must be a string."))
        return query.strip()

    @api.model
    def _normalize_keywords(self, keywords):
        if keywords is None:
            return []
        if isinstance(keywords, str):
            raise ValidationError(
                _("Keywords must be a list of strings, not a single string.")
            )
        if not isinstance(keywords, (list, tuple)):
            raise ValidationError(_("Keywords must be a list of strings."))
        cleaned = []
        seen = set()
        for raw in keywords:
            if raw is None:
                continue
            if not isinstance(raw, str):
                raise ValidationError(_("Each keyword must be a string."))
            term = raw.strip()
            if not term:
                continue
            if len(term) > MAX_KEYWORD_LENGTH:
                raise ValidationError(
                    _("Keyword exceeds maximum length of %d characters.")
                    % MAX_KEYWORD_LENGTH
                )
            key = term.casefold()
            if key not in seen:
                seen.add(key)
                cleaned.append(term)
            if len(cleaned) > MAX_KEYWORDS:
                raise ValidationError(
                    _("At most %d keywords are allowed per search.") % MAX_KEYWORDS
                )
        return cleaned

    @api.model
    def _resolve_search_mode(self, query, keywords, raw_domain):
        has_query = bool(query)
        has_keywords = bool(keywords)
        has_domain = bool(raw_domain)
        if has_query and has_keywords:
            return "hybrid"
        if has_query:
            return "semantic"
        if has_keywords:
            return "keyword"
        if has_domain:
            return "domain"
        return None

    @api.model
    def _get_source_search_config(self, model_name, security_scope="default"):
        """Return normalized search configuration for a source model."""
        default_config = {
            "title_fields": [],
            "body_fields": [],
            "domain_schema": {},
            "convert_domain_term": None,
            "extract_lexical_excerpt": None,
        }
        if not model_name or model_name not in self.env:
            return default_config
        source_model = self.env[model_name]
        if source_model._abstract or source_model._transient:
            return default_config
        if hasattr(source_model, "llm_knowledge_search_config"):
            custom = source_model.llm_knowledge_search_config(
                security_scope=security_scope
            ) or {}
            merged = dict(default_config)
            merged.update(custom)
            return merged
        if "name" in source_model._fields and source_model._fields["name"].store:
            default_config["title_fields"] = ["name"]
        return default_config

    @api.model
    def _validate_scalar_value(self, value, field_type, field_name, spec, allow_false=True):
        if value is None or value is False:
            if field_type == "bool":
                return False
            if allow_false:
                return False
            raise ValidationError(
                _("Domain value for '%s' cannot be empty.") % field_name
            )
        if field_type in ("int", "m2o", "m2m"):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValidationError(
                    _("Domain value for '%s' must be an integer.") % field_name
                )
            return value
        if field_type == "bool":
            if not isinstance(value, bool):
                raise ValidationError(
                    _("Domain value for '%s' must be a boolean.") % field_name
                )
            return value
        if field_type in ("char", "selection"):
            if not isinstance(value, str):
                raise ValidationError(
                    _("Domain value for '%s' must be a string.") % field_name
                )
            if len(value) > 500:
                raise ValidationError(
                    _("Domain value for '%s' exceeds maximum length.") % field_name
                )
            allowed_values = spec.get("selection")
            if field_type == "selection" and allowed_values and value not in allowed_values:
                raise ValidationError(
                    _("Unsupported value '%s' for domain field '%s'.")
                    % (value, field_name)
                )
            return value
        raise ValidationError(
            _("Unsupported domain field type '%s' for '%s'.") % (field_type, field_name)
        )

    @api.model
    def _validate_domain_value(self, value, operator, field_name, spec):
        field_type = spec["type"]
        if operator in ("in", "not in"):
            if not isinstance(value, (list, tuple)):
                raise ValidationError(
                    _("Operator '%s' for '%s' requires a list value.")
                    % (operator, field_name)
                )
            if len(value) > MAX_IN_VALUES:
                raise ValidationError(
                    _("Operator '%s' for '%s' exceeds %d items.")
                    % (operator, field_name, MAX_IN_VALUES)
                )
            return [
                self._validate_scalar_value(
                    item, field_type, field_name, spec, allow_false=False
                )
                for item in value
            ]
        return self._validate_scalar_value(
            value, field_type, field_name, spec, allow_false=(operator in ("=", "!="))
        )

    @api.model
    def _validate_domain(self, raw_domain, allowed_schema, converter=None):
        """Validate a JSON Odoo-style domain against an explicit field/operator whitelist.

        Supports prefix Polish notation (``&``, ``|``, ``!``) and 3-element predicates
        ``[field, operator, value]``. Rejects unknown fields, dotted traversals not
        explicitly whitelisted, unsupported operators, wrong types, and malformed syntax.
        """
        if raw_domain is None:
            return []
        if not isinstance(raw_domain, (list, tuple)):
            raise ValidationError(
                _("Domain must be a list of [field, operator, value] predicates.")
            )
        if not raw_domain:
            return []
        if len(raw_domain) > MAX_DOMAIN_CLAUSES * 2:
            raise ValidationError(
                _("Domain exceeds maximum allowed size.")
            )

        normalized = []
        clause_count = 0
        # Validate Polish notation arity: track pending operand slots.
        # In Odoo domains, top-level items are implicitly ANDed together.
        stack = []

        for item in raw_domain:
            if isinstance(item, str):
                if item not in ("&", "|", "!"):
                    raise ValidationError(
                        _("Unsupported domain logical operator '%s'.") % item
                    )
                needed = 1 if item == "!" else 2
                stack.append(needed)
                normalized.append(item)
                continue

            if not isinstance(item, (list, tuple)) or len(item) != 3:
                raise ValidationError(
                    _("Each domain predicate must be a 3-element [field, operator, value] list.")
                )
            clause_count += 1
            if clause_count > MAX_DOMAIN_CLAUSES:
                raise ValidationError(
                    _("Domain exceeds maximum of %d predicates.") % MAX_DOMAIN_CLAUSES
                )

            field_name, operator, value = item
            if not isinstance(field_name, str) or field_name not in allowed_schema:
                raise ValidationError(
                    _("Domain field '%s' is not allowed.") % (field_name,)
                )
            spec = allowed_schema[field_name]
            if not isinstance(operator, str) or operator not in spec["operators"]:
                raise ValidationError(
                    _("Operator '%s' is not allowed for domain field '%s'.")
                    % (operator, field_name)
                )
            clean_value = self._validate_domain_value(value, operator, field_name, spec)
            if converter is not None:
                converted = converter(field_name, operator, clean_value)
                normalized.append(converted)
            else:
                normalized.append((spec["field"], operator, clean_value))

            # Consume one operand from active prefix operators
            while stack:
                stack[-1] -= 1
                if stack[-1] == 0:
                    stack.pop()
                else:
                    break

        if stack:
            raise ValidationError(
                _("Malformed domain: logical operator is missing operands.")
            )
        return normalized

    @api.model
    def _score_lexical_match(self, title_text, body_text, keywords):
        """Score a candidate deterministically against normalized keywords.

        Tiers:
        - 4: exact case-insensitive title match
        - 3: exact identifier / whole-token match in title
        - 2: substring / phrase match in title
        - 1: phrase / substring match in body/chunk content
        """
        title_low = (title_text or "").strip().casefold()
        body_low = (body_text or "").casefold()
        matched_keywords = []
        best_tier = 0
        for kw in keywords:
            kw_low = kw.casefold()
            tier = 0
            if title_low:
                if kw_low == title_low:
                    tier = 4
                elif re.search(
                    rf"(?<![A-Za-z0-9]){re.escape(kw_low)}(?![A-Za-z0-9])",
                    title_low,
                ):
                    tier = 3
                elif kw_low in title_low:
                    tier = 2
            if tier == 0 and body_low and kw_low in body_low:
                tier = 1
            if tier > 0:
                matched_keywords.append(kw)
                if tier > best_tier:
                    best_tier = tier

        exact_title_match = best_tier >= 3
        return {
            "matched_keywords": matched_keywords,
            "exact_title_match": exact_title_match,
            "best_tier": best_tier,
            "match_count": len(matched_keywords),
            "lexical_sort_key": (
                1 if exact_title_match else 0,
                best_tier,
                len(matched_keywords),
            ),
        }

    @api.model
    def _extract_snippet(self, text, keywords, max_length=300):
        """Return a bounded excerpt centered around the first keyword hit."""
        clean = (text or "").strip()
        if not clean:
            return ""
        if not keywords or len(clean) <= max_length:
            return clean[:max_length]
        low = clean.casefold()
        first_pos = None
        for kw in keywords:
            pos = low.find(kw.casefold())
            if pos != -1 and (first_pos is None or pos < first_pos):
                first_pos = pos
        if first_pos is None:
            return clean[:max_length]
        half = max_length // 3
        start = max(0, first_pos - half)
        end = min(len(clean), start + max_length)
        if end - start < max_length and start > 0:
            start = max(0, end - max_length)
        snippet = clean[start:end].strip()
        if start > 0:
            snippet = "..." + snippet
        if end < len(clean):
            snippet = snippet + "..."
        return snippet

    @api.model
    def _build_keyword_orm_domain(self, field_names, keywords):
        """Build an OR-combined case-insensitive ORM domain across fields and keywords."""
        clauses = []
        for field_name in field_names:
            for kw in keywords:
                clauses.append([(field_name, "ilike", kw)])
        if not clauses:
            return [(0, "=", 1)]
        return list(Domain.OR(clauses))

    @api.model
    def _fuse_candidates(self, lexical_items, semantic_items, limit):
        """Deterministically merge, deduplicate, and rank lexical + semantic candidates.

        - Exact title/identifier matches take precedence.
        - Other candidates use Reciprocal Rank Fusion (RRF, k=60) so incomparable
          lexical and cosine similarity scores are never added directly.
        - Collisions across branches are deduplicated before applying ``limit``.
        """
        merged = {}

        for lex_rank, item in enumerate(lexical_items, start=1):
            key = item["key"]
            entry = dict(item)
            entry["keyword_rank"] = lex_rank
            entry["semantic_rank"] = None
            entry["semantic_score"] = None
            entry["match_type"] = "keyword"
            merged[key] = entry

        for sem_rank, item in enumerate(semantic_items, start=1):
            key = item["key"]
            sem_score = float(item["semantic_score"])
            if key in merged:
                entry = merged[key]
                entry["semantic_rank"] = sem_rank
                entry["semantic_score"] = round(sem_score, 4)
                entry["match_type"] = "both"
                # Merge semantic chunks if present so hybrid keeps the best chunks
                if item.get("chunks") and entry.get("chunks") is not None:
                    seen_chunk_ids = {c.id for c in entry["chunks"]}
                    for chunk in item["chunks"]:
                        if chunk.id not in seen_chunk_ids:
                            entry["chunks"].append(chunk)
                            seen_chunk_ids.add(chunk.id)
                if item.get("chunk_scores"):
                    scores = dict(entry.get("chunk_scores") or {})
                    scores.update(item["chunk_scores"])
                    entry["chunk_scores"] = scores
                if not entry.get("excerpt") and item.get("excerpt"):
                    entry["excerpt"] = item["excerpt"]
            else:
                entry = dict(item)
                entry["keyword_rank"] = None
                entry["semantic_rank"] = sem_rank
                entry["semantic_score"] = round(sem_score, 4)
                entry["matched_keywords"] = []
                entry["exact_title_match"] = False
                entry["best_tier"] = 0
                entry["match_type"] = "semantic"
                merged[key] = entry

        ranked = []
        for entry in merged.values():
            lex_r = entry["keyword_rank"]
            sem_r = entry["semantic_rank"]
            rrf = (1.0 / (RRF_K + lex_r) if lex_r else 0.0) + (
                1.0 / (RRF_K + sem_r) if sem_r else 0.0
            )
            entry["fusion_score"] = round(rrf, 6)
            exact_flag = 1 if entry.get("exact_title_match") else 0
            exact_tier = entry.get("best_tier", 0) if exact_flag else 0
            tie_id = entry.get("tie_id", 0)
            ranked.append(
                (
                    exact_flag,
                    exact_tier,
                    rrf,
                    entry["semantic_score"] if entry["semantic_score"] is not None else -1.0,
                    -tie_id,
                    entry,
                )
            )

        ranked.sort(key=lambda row: row[:5], reverse=True)
        return [row[5] for row in ranked[:limit]]
