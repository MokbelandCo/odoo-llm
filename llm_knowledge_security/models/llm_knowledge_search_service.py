"""Permission-aware shared keyword, semantic, and hybrid knowledge search service."""

from collections import defaultdict
import logging

from odoo import _, api, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Domain
from odoo.tools import html2plaintext

from odoo.addons.llm_knowledge.models.llm_knowledge_search_service import (
    DEFAULT_RESOURCE_DOMAIN_SCHEMA,
    MAX_LEXICAL_CANDIDATES,
)

from .common import AUTHORIZATION_GUARD

_logger = logging.getLogger(__name__)


class LLMKnowledgeSearchServiceSecurity(models.AbstractModel):
    _inherit = "llm.knowledge.search.service"

    @api.model
    def _collection_source_models(self, collection_sudo):
        """Return distinct source model names linked to resources in this collection."""
        self.env["llm.resource"].flush_model(["res_model", "collection_ids"])
        self.env["llm.knowledge.collection"].flush_model(["resource_ids"])
        self.env.cr.execute(
            """
            SELECT DISTINCT r.res_model
            FROM llm_resource r
            JOIN llm_knowledge_resource_collection_rel rel ON rel.resource_id = r.id
            WHERE rel.collection_id = %s
              AND r.res_model IS NOT NULL
              AND r.res_model != ''
            """,
            (collection_sudo.id,),
        )
        return [row[0] for row in self.env.cr.fetchall() if row[0] in self.env]

    @api.model
    def _validate_and_split_collection_domain(
        self, raw_domain, collection_sudo, source_model=None
    ):
        """Validate caller domain against resource + collection source model schemas.

        Returns ``(resource_domain, chunk_domain, source_domain, resolved_source_model)``.
        """
        if raw_domain is None:
            return [], [], [], source_model
        if not isinstance(raw_domain, (list, tuple)):
            raise ValidationError(
                _("Domain must be a list of [field, operator, value] predicates.")
            )
        if not raw_domain:
            return [], [], [], source_model

        source_models = (
            [source_model]
            if source_model
            else self._collection_source_models(collection_sudo)
        )
        source_configs = {
            mname: self._get_source_search_config(mname) for mname in source_models
        }

        # Map non-resource metadata fields to the source model that declares them.
        combined_schema = {}
        field_owner = {}
        for fname, spec in DEFAULT_RESOURCE_DOMAIN_SCHEMA.items():
            combined_schema[fname] = spec
            field_owner[fname] = ("resource", None)

        for mname, cfg in source_configs.items():
            for fname, spec in (cfg.get("domain_schema") or {}).items():
                if fname in DEFAULT_RESOURCE_DOMAIN_SCHEMA:
                    continue
                if fname not in combined_schema:
                    combined_schema[fname] = spec
                    field_owner[fname] = ("source", mname)
                elif field_owner[fname][1] != mname:
                    # Ambiguous across multiple source models in one collection
                    field_owner[fname] = ("ambiguous", None)

        # First pass: validate full domain structure, fields, operators, and value types.
        # Track which scopes (resource vs source model) are referenced.
        referenced_scopes = set()

        def _check_and_tag(field_name, op, val):
            scope, owner_model = field_owner[field_name]
            if scope == "ambiguous":
                raise ValidationError(
                    _(
                        "Domain field '%s' is ambiguous across multiple source models in this collection; filter by 'source_model' first."
                    )
                    % field_name
                )
            referenced_scopes.add((scope, owner_model))
            return (field_name, op, val)

        tagged_domain = self._validate_domain(
            raw_domain, combined_schema, converter=_check_and_tag
        )

        # Determine if domain is pure resource, pure single-source, or top-level AND mix.
        source_owners = {owner for scope, owner in referenced_scopes if scope == "source"}
        if len(source_owners) > 1:
            raise ValidationError(
                _("A single domain cannot filter fields from multiple distinct source models.")
            )
        resolved_source_model = (
            next(iter(source_owners)) if source_owners else source_model
        )

        has_resource = any(scope == "resource" for scope, _ in referenced_scopes)
        has_source = bool(source_owners)

        def _to_resource_chunk_terms(terms):
            res_terms = []
            chk_terms = []
            for item in terms:
                if isinstance(item, str):
                    res_terms.append(item)
                    chk_terms.append(item)
                else:
                    fname, op, val = item
                    spec = DEFAULT_RESOURCE_DOMAIN_SCHEMA[fname]
                    res_terms.append((spec["field"], op, val))
                    chk_terms.append((spec["chunk_field"], op, val))
            return res_terms, chk_terms

        def _to_source_terms(terms, mname):
            cfg = source_configs[mname]
            schema = cfg.get("domain_schema") or {}
            converter = cfg.get("convert_domain_term")
            out = []
            for item in terms:
                if isinstance(item, str):
                    out.append(item)
                else:
                    fname, op, val = item
                    if converter is not None:
                        out.append(converter(fname, op, val))
                    else:
                        out.append((schema[fname]["field"], op, val))
            return out

        if has_resource and not has_source:
            res_dom, chk_dom = _to_resource_chunk_terms(tagged_domain)
            return res_dom, chk_dom, [], resolved_source_model

        if has_source and not has_resource:
            src_dom = _to_source_terms(tagged_domain, resolved_source_model)
            return [], [], src_dom, resolved_source_model

        # Mixed resource + source predicates: only allow if no logical operator spans both scopes.
        # Split into top-level sub-expressions (Polish notation chunks).
        res_exprs = []
        src_exprs = []
        idx = 0
        while idx < len(tagged_domain):
            expr = []
            needed = 1
            while needed > 0:
                tok = tagged_domain[idx]
                expr.append(tok)
                idx += 1
                if tok in ("&", "|"):
                    needed += 1
                elif tok == "!":
                    pass
                else:
                    needed -= 1
            expr_scopes = {
                field_owner[tok[0]][0] for tok in expr if not isinstance(tok, str)
            }
            if len(expr_scopes) > 1:
                raise ValidationError(
                    _(
                        "Logical operators cannot combine resource-level and source-level domain fields in the same expression."
                    )
                )
            if "resource" in expr_scopes:
                res_exprs.extend(expr)
            else:
                src_exprs.extend(expr)

        res_dom, chk_dom = _to_resource_chunk_terms(res_exprs)
        src_dom = _to_source_terms(src_exprs, resolved_source_model)
        return res_dom, chk_dom, src_dom, resolved_source_model

    @api.model
    def _filter_allowed_source_ids(
        self, model_name, candidate_ids, source_domain=None, source_options=None
    ):
        """Return authorized readable source records matching source_domain and candidate hook."""
        if not candidate_ids or model_name not in self.env:
            return self.env[model_name] if model_name in self.env else []
        Model = self.env[model_name].with_context(**(source_options or {}))
        if not Model.has_access("read"):
            return Model.browse()
        dom = [("id", "in", list(candidate_ids))]
        if source_domain:
            dom = list(Domain.AND([list(source_domain), dom]))
        records = Model.search(dom)
        if hasattr(records, "llm_knowledge_candidate_allowed"):
            records = records.filtered(
                lambda rec: rec.llm_knowledge_candidate_allowed()
            )
        return records

    @api.model
    def _read_source_text_map(self, resources_sudo, source_options=None):
        """Batch-read readable title and body text from source records (no N+1)."""
        by_model = defaultdict(list)
        for res in resources_sudo:
            if res.res_model and res.res_id and res.res_model in self.env:
                by_model[res.res_model].append(res.res_id)

        text_map = {}
        for model_name, res_ids in by_model.items():
            Model = self.env[model_name].with_context(**(source_options or {}))
            if Model._abstract or Model._transient or not Model.has_access("read"):
                continue
            cfg = self._get_source_search_config(model_name)
            title_fields = [f for f in cfg["title_fields"] if f in Model._fields]
            body_fields = [f for f in cfg["body_fields"] if f in Model._fields]
            readable = Model.search([("id", "in", list(set(res_ids)))])
            if not readable:
                continue
            for rec in readable:
                title_parts = []
                for fname in title_fields:
                    val = rec[fname]
                    if val:
                        title_parts.append(str(val))
                body_parts = []
                for fname in body_fields:
                    val = rec[fname]
                    if val:
                        field_obj = Model._fields[fname]
                        body_parts.append(
                            html2plaintext(val)
                            if field_obj.type == "html"
                            else str(val)
                        )
                text_map[(model_name, rec.id)] = {
                    "record": rec,
                    "title": " ".join(title_parts).strip(),
                    "body": "\n".join(body_parts).strip(),
                    "config": cfg,
                }
        return text_map

    @api.model
    def _lexical_search_collection(
        self,
        collection,
        keywords,
        resource_domain=None,
        source_model=None,
        source_domain=None,
        source_options=None,
        resource_limit=5,
        chunks_per_resource=1,
    ):
        """Authorized lexical (or domain-only) search within a collection.

        Performs zero embedding or vector store calls.
        """
        collection_sudo = collection.sudo()
        Resource = self.env["llm.resource"]
        Chunk = self.env["llm.knowledge.chunk"]

        base_res_domain = [("collection_ids", "in", [collection_sudo.id])]
        if resource_domain:
            base_res_domain = list(Domain.AND([base_res_domain, list(resource_domain)]))
        if source_model:
            base_res_domain = list(
                Domain.AND([base_res_domain, [("res_model", "=", source_model)]])
            )

        guarded_res = Resource.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD)
        guarded_chunk = Chunk.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD)

        candidate_res_ids = set()

        if keywords:
            # 1. Resources matching name or content
            res_kw_dom = self._build_keyword_orm_domain(["name", "content"], keywords)
            matched_res = super(type(Resource), guarded_res).search_fetch(
                list(Domain.AND([base_res_domain, res_kw_dom])),
                [],
                limit=MAX_LEXICAL_CANDIDATES,
            )
            candidate_res_ids.update(matched_res.ids)

            # 2. Chunks in this collection matching content
            chunk_kw_dom = self._build_keyword_orm_domain(["content"], keywords)
            chunk_base = [("resource_id.collection_ids", "in", [collection_sudo.id])]
            if source_model:
                chunk_base.append(("resource_id.res_model", "=", source_model))
            matched_chunks = super(type(Chunk), guarded_chunk).search_fetch(
                list(Domain.AND([chunk_base, chunk_kw_dom])),
                ["resource_id"],
                limit=MAX_LEXICAL_CANDIDATES * 2,
            )
            candidate_res_ids.update(matched_chunks.sudo().mapped("resource_id").ids)

            # 3. Readable source records matching configured title/body fields
            models_to_check = (
                [source_model]
                if source_model
                else self._collection_source_models(collection_sudo)
            )
            for mname in models_to_check:
                Model = self.env[mname].with_context(**(source_options or {}))
                if Model._abstract or Model._transient or not Model.has_access("read"):
                    continue
                cfg = self._get_source_search_config(mname)
                search_fields = [
                    f
                    for f in (cfg["title_fields"] + cfg["body_fields"])
                    if f in Model._fields and Model._fields[f].store
                ]
                if not search_fields:
                    continue
                src_kw_dom = self._build_keyword_orm_domain(search_fields, keywords)
                if source_domain and mname == source_model:
                    src_kw_dom = list(Domain.AND([list(source_domain), src_kw_dom]))
                src_hits = Model.search(src_kw_dom, limit=MAX_LEXICAL_CANDIDATES)
                if src_hits:
                    linked = super(type(Resource), guarded_res).search_fetch(
                        list(
                            Domain.AND(
                                [
                                    base_res_domain,
                                    [
                                        ("res_model", "=", mname),
                                        ("res_id", "in", src_hits.ids),
                                    ],
                                ]
                            )
                        ),
                        [],
                        limit=MAX_LEXICAL_CANDIDATES,
                    )
                    candidate_res_ids.update(linked.ids)
        else:
            # Domain-only bounded lookup
            matched_res = super(type(Resource), guarded_res).search_fetch(
                base_res_domain,
                [],
                limit=MAX_LEXICAL_CANDIDATES,
                order="id asc",
            )
            candidate_res_ids.update(matched_res.ids)

        if not candidate_res_ids:
            return []

        # Re-apply base_res_domain (to ensure chunk hits also satisfy resource_domain)
        # and authorize every candidate resource as the current user.
        scoped_res = super(type(Resource), guarded_res).search_fetch(
            list(
                Domain.AND(
                    [base_res_domain, [("id", "in", list(candidate_res_ids))]]
                )
            ),
            [],
            limit=MAX_LEXICAL_CANDIDATES,
        )
        authorized_resources = scoped_res._llm_authorized_records()
        if not authorized_resources:
            return []

        authorized_sudo = authorized_resources.sudo()

        # Apply source_domain and llm_knowledge_candidate_allowed when source_model is active
        if source_model and (source_domain is not None or source_options):
            candidate_src_ids = [
                r.res_id
                for r in authorized_sudo
                if r.res_model == source_model and r.res_id
            ]
            allowed_src = self._filter_allowed_source_ids(
                source_model,
                candidate_src_ids,
                source_domain=source_domain,
                source_options=source_options,
            )
            allowed_src_ids = set(allowed_src.ids)
            authorized_resources = authorized_resources.filtered(
                lambda r, allowed=allowed_src_ids: (
                    r.sudo().res_model == source_model
                    and r.sudo().res_id in allowed
                )
            )
            if not authorized_resources:
                return []
            authorized_sudo = authorized_resources.sudo()

        # Batch fetch chunks for authorized resources (no N+1)
        all_chunks = super(type(Chunk), guarded_chunk).search_fetch(
            [("resource_id", "in", authorized_resources.ids)],
            ["resource_id", "sequence", "content", "name"],
            order="sequence asc, id asc",
        )
        chunks_by_res = defaultdict(list)
        for chk in all_chunks:
            chunks_by_res[chk.sudo().resource_id.id].append(chk)

        source_text_map = self._read_source_text_map(
            authorized_sudo, source_options=source_options
        )

        scored = []
        for res in authorized_resources:
            res_sudo = res.sudo()
            src_info = source_text_map.get((res_sudo.res_model, res_sudo.res_id))
            title_text = (
                (src_info["title"] if src_info and src_info["title"] else "")
                or res_sudo.name
                or ""
            )
            res_chunks = chunks_by_res.get(res.id, [])
            chunk_texts = "\n".join((c.content or "") for c in res_chunks)
            body_text = "\n".join(
                part
                for part in (
                    src_info["body"] if src_info else "",
                    res_sudo.content or "",
                    chunk_texts,
                )
                if part
            )

            if keywords:
                lex = self._score_lexical_match(title_text, body_text, keywords)
                if not lex["matched_keywords"]:
                    continue
                # Order chunks within resource: keyword-matching chunks first
                ranked_chunks = sorted(
                    res_chunks,
                    key=lambda c: (
                        -self._score_lexical_match("", c.content or "", keywords)[
                            "match_count"
                        ],
                        c.sequence,
                        c.id,
                    ),
                )[:chunks_per_resource]
            else:
                lex = {
                    "matched_keywords": [],
                    "exact_title_match": False,
                    "best_tier": 0,
                    "match_count": 0,
                    "lexical_sort_key": (0, 0, 0),
                }
                ranked_chunks = res_chunks[:chunks_per_resource]

            excerpt = ""
            if ranked_chunks:
                excerpt = self._extract_snippet(ranked_chunks[0].content, keywords)
            elif src_info and src_info["config"].get("extract_lexical_excerpt"):
                excerpt = src_info["config"]["extract_lexical_excerpt"](
                    src_info["record"], keywords, 300
                )
            else:
                excerpt = self._extract_snippet(
                    (src_info["body"] if src_info else "")
                    or res_sudo.content
                    or title_text,
                    keywords,
                )

            scored.append(
                {
                    "key": res.id,
                    "tie_id": res.id,
                    "resource": res,
                    "chunks": ranked_chunks,
                    "chunk_scores": {},
                    "excerpt": excerpt,
                    "matched_keywords": lex["matched_keywords"],
                    "exact_title_match": lex["exact_title_match"],
                    "best_tier": lex["best_tier"],
                    "lexical_sort_key": lex["lexical_sort_key"],
                }
            )

        scored.sort(
            key=lambda item: (
                item["lexical_sort_key"],
                -item["tie_id"],
            ),
            reverse=True,
        )
        return scored[: max(resource_limit * 3, resource_limit)]

    @api.model
    def search_collection(
        self,
        collection,
        query=None,
        keywords=None,
        domain=None,
        resource_limit=5,
        chunks_per_resource=1,
        similarity_cutoff=0.5,
        source_model=None,
        source_domain=None,
        source_options=None,
        max_candidates=None,
        allow_empty=False,
    ):
        """Unified permission-aware search on a knowledge collection.

        Supports ``semantic`` (query only), ``keyword`` (keywords only),
        ``hybrid`` (both), and ``domain`` (bounded domain-only) modes.
        """
        if not collection:
            raise AccessError("Knowledge collection not found.")
        collection_sudo = collection.sudo().exists()
        if not collection_sudo:
            raise AccessError("Knowledge collection not found.")
        collection._llm_check_collection_access()

        clean_query = self._normalize_query(query)
        clean_keywords = self._normalize_keywords(keywords)
        resource_limit = max(1, min(int(resource_limit or 5), 100))
        chunks_per_resource = max(1, min(int(chunks_per_resource or 1), 20))
        similarity_cutoff = float(
            0.5 if similarity_cutoff is None else similarity_cutoff
        )

        # Validate domain BEFORE any search or provider call
        (
            res_domain,
            chunk_domain,
            extra_source_domain,
            resolved_source_model,
        ) = self._validate_and_split_collection_domain(
            domain, collection_sudo, source_model=source_model
        )

        search_mode = self._resolve_search_mode(
            clean_query, clean_keywords, res_domain or extra_source_domain
        )
        if search_mode is None:
            if not allow_empty:
                raise UserError(
                    _(
                        "At least one of query, keywords, or domain must be provided."
                    )
                )
            return {
                "search_mode": "empty",
                "results": [],
                "incomplete": False,
                "examined_candidates": 0,
                "status": "ok",
                "degraded": False,
                "semantic_error": None,
            }

        combined_source_domain = None
        if resolved_source_model:
            parts = []
            if source_domain:
                parts.append(list(source_domain))
            if extra_source_domain:
                parts.append(list(extra_source_domain))
            if parts:
                combined_source_domain = list(Domain.AND(parts))
            elif source_domain is not None:
                combined_source_domain = []

        lexical_items = []
        semantic_items = []
        incomplete = False
        examined_candidates = 0
        degraded = False
        semantic_error = None

        if search_mode in ("keyword", "hybrid", "domain"):
            lexical_items = self._lexical_search_collection(
                collection=collection,
                keywords=clean_keywords,
                resource_domain=res_domain,
                source_model=resolved_source_model,
                source_domain=combined_source_domain,
                source_options=source_options,
                resource_limit=resource_limit,
                chunks_per_resource=chunks_per_resource,
            )

        if search_mode in ("semantic", "hybrid"):
            try:
                secured = self.env["llm.knowledge.chunk"].llm_secure_semantic_search(
                    query=clean_query,
                    collection=collection,
                    resource_limit=resource_limit,
                    chunks_per_resource=chunks_per_resource,
                    similarity_cutoff=similarity_cutoff,
                    domain=chunk_domain or None,
                    source_model=resolved_source_model,
                    source_domain=combined_source_domain,
                    source_options=source_options,
                    max_candidates=max_candidates,
                )
                incomplete = secured["incomplete"]
                examined_candidates = secured["examined_candidates"]

                by_res = {}
                res_order = []
                for item in secured["results"]:
                    chunk = item["chunk"]
                    res = chunk.sudo().resource_id
                    if res.id not in by_res:
                        by_res[res.id] = {
                            "key": res.id,
                            "tie_id": res.id,
                            "resource": res.with_env(self.env),
                            "chunks": [],
                            "chunk_scores": {},
                            "semantic_score": float(item["score"]),
                            "excerpt": (chunk.content or "")[:300],
                        }
                        res_order.append(res.id)
                    entry = by_res[res.id]
                    entry["chunks"].append(chunk)
                    entry["chunk_scores"][chunk.id] = float(item["score"])
                    if float(item["score"]) > entry["semantic_score"]:
                        entry["semantic_score"] = float(item["score"])
                semantic_items = [by_res[rid] for rid in res_order]
            except (AccessError, ValidationError):
                raise
            except Exception as exc:
                if search_mode == "semantic":
                    raise
                _logger.warning(
                    "Hybrid semantic branch degraded to lexical for collection %s: %s",
                    collection_sudo.id,
                    exc,
                )
                degraded = True
                semantic_error = str(exc)

        if search_mode == "semantic":
            fused = self._fuse_candidates([], semantic_items, resource_limit)
        elif search_mode == "keyword":
            fused = self._fuse_candidates(lexical_items, [], resource_limit)
        elif search_mode == "domain":
            fused = self._fuse_candidates(lexical_items, [], resource_limit)
            for entry in fused:
                entry["match_type"] = "domain"
        else:
            fused = self._fuse_candidates(lexical_items, semantic_items, resource_limit)

        # Flatten to chunk-level (or source-level when resource has no chunks) rows
        flat_results = []
        for entry in fused:
            chunks = (entry.get("chunks") or [])[:chunks_per_resource]
            chunk_scores = entry.get("chunk_scores") or {}
            if chunks:
                for chunk in chunks:
                    c_score = chunk_scores.get(chunk.id)
                    flat_results.append(
                        {
                            "chunk": chunk,
                            "resource": entry["resource"],
                            "content": chunk.content,
                            "score": c_score,
                            "semantic_score": (
                                round(c_score, 4)
                                if c_score is not None
                                else entry.get("semantic_score")
                            ),
                            "match_type": entry["match_type"],
                            "matched_keywords": entry.get("matched_keywords", []),
                            "keyword_rank": entry.get("keyword_rank"),
                            "fusion_score": entry.get("fusion_score"),
                        }
                    )
            else:
                # Authorized resource without chunks: bounded source-level result
                flat_results.append(
                    {
                        "chunk": None,
                        "resource": entry["resource"],
                        "content": entry.get("excerpt")
                        or entry["resource"].sudo().name
                        or "",
                        "score": None,
                        "semantic_score": entry.get("semantic_score"),
                        "match_type": entry["match_type"],
                        "matched_keywords": entry.get("matched_keywords", []),
                        "keyword_rank": entry.get("keyword_rank"),
                        "fusion_score": entry.get("fusion_score"),
                    }
                )

        return {
            "search_mode": search_mode,
            "results": flat_results,
            "incomplete": incomplete,
            "examined_candidates": examined_candidates,
            "status": "degraded" if degraded else "ok",
            "degraded": degraded,
            "semantic_error": semantic_error,
        }

    @api.model
    def search_source_records(
        self,
        source_model,
        collection=None,
        query=None,
        keywords=None,
        domain=None,
        base_source_domain=None,
        source_options=None,
        limit=20,
        similarity_cutoff=0.5,
    ):
        """Unified permission-aware search returning authorized source records.

        Used by domain-specific tools (such as MH Knowledge Base article tools):
        - Semantic branch uses ``llm_secure_semantic_search`` on ``collection``.
        - Lexical branch queries ``source_model`` directly as the current user using
          its ``llm_knowledge_search_config()`` so keyword matching works even when
          embeddings/chunks are absent or the vector provider is unavailable.
        - Hybrid branch merges, deduplicates, and ranks both via ``_fuse_candidates``.
        """
        if source_model not in self.env:
            raise ValidationError(_("Unknown source model '%s'.") % source_model)
        Model = self.env[source_model].with_context(**(source_options or {}))
        cfg = self._get_source_search_config(source_model)

        clean_query = self._normalize_query(query)
        clean_keywords = self._normalize_keywords(keywords)
        limit = max(1, min(int(limit or 20), 100))
        similarity_cutoff = float(
            0.5 if similarity_cutoff is None else similarity_cutoff
        )

        validated_domain = self._validate_domain(
            domain,
            cfg.get("domain_schema") or {},
            converter=cfg.get("convert_domain_term"),
        )

        search_mode = self._resolve_search_mode(
            clean_query, clean_keywords, validated_domain
        )
        combined_domain_parts = []
        if base_source_domain:
            combined_domain_parts.append(list(base_source_domain))
        if validated_domain:
            combined_domain_parts.append(list(validated_domain))
        combined_source_domain = (
            list(Domain.AND(combined_domain_parts)) if combined_domain_parts else []
        )

        if search_mode is None:
            return {
                "search_mode": "empty",
                "results": [],
                "status": "ok",
                "degraded": False,
                "semantic_error": None,
                "validated_domain": validated_domain,
            }

        lexical_items = []
        semantic_items = []
        degraded = False
        semantic_error = None

        if search_mode in ("keyword", "hybrid", "domain") and Model.has_access("read"):
            title_fields = [
                f for f in cfg["title_fields"] if f in Model._fields and Model._fields[f].store
            ]
            body_fields = [
                f for f in cfg["body_fields"] if f in Model._fields and Model._fields[f].store
            ]
            search_fields = title_fields + body_fields

            lex_dom = list(combined_source_domain)
            if clean_keywords:
                if not search_fields:
                    lex_records = Model.browse()
                else:
                    kw_dom = self._build_keyword_orm_domain(search_fields, clean_keywords)
                    lex_dom = (
                        list(Domain.AND([lex_dom, kw_dom])) if lex_dom else kw_dom
                    )
                    lex_records = Model.search(lex_dom, limit=MAX_LEXICAL_CANDIDATES)
            else:
                lex_records = Model.search(lex_dom, limit=MAX_LEXICAL_CANDIDATES)

            if lex_records and hasattr(lex_records, "llm_knowledge_candidate_allowed"):
                lex_records = lex_records.filtered(
                    lambda rec: rec.llm_knowledge_candidate_allowed()
                )

            for rec in lex_records:
                title_text = " ".join(
                    str(rec[f]) for f in title_fields if rec[f]
                ).strip()
                body_parts = []
                for f in body_fields:
                    val = rec[f]
                    if val:
                        body_parts.append(
                            html2plaintext(val)
                            if Model._fields[f].type == "html"
                            else str(val)
                        )
                body_text = "\n".join(body_parts).strip()

                if clean_keywords:
                    lex = self._score_lexical_match(
                        title_text, body_text, clean_keywords
                    )
                    if not lex["matched_keywords"]:
                        continue
                else:
                    lex = {
                        "matched_keywords": [],
                        "exact_title_match": False,
                        "best_tier": 0,
                        "match_count": 0,
                        "lexical_sort_key": (0, 0, 0),
                    }

                if cfg.get("extract_lexical_excerpt"):
                    excerpt = cfg["extract_lexical_excerpt"](rec, clean_keywords, 300)
                else:
                    excerpt = self._extract_snippet(body_text or title_text, clean_keywords)

                lexical_items.append(
                    {
                        "key": rec.id,
                        "tie_id": rec.id,
                        "record": rec,
                        "excerpt": excerpt,
                        "matched_keywords": lex["matched_keywords"],
                        "exact_title_match": lex["exact_title_match"],
                        "best_tier": lex["best_tier"],
                        "lexical_sort_key": lex["lexical_sort_key"],
                    }
                )

            lexical_items.sort(
                key=lambda item: (item["lexical_sort_key"], -item["tie_id"]),
                reverse=True,
            )
            lexical_items = lexical_items[: max(limit * 3, limit)]

        if search_mode in ("semantic", "hybrid"):
            if not collection:
                if search_mode == "semantic":
                    return {
                        "search_mode": "semantic",
                        "results": [],
                        "status": "ok",
                        "degraded": False,
                        "semantic_error": None,
                        "validated_domain": validated_domain,
                    }
                degraded = True
                semantic_error = "Knowledge collection not available."
            else:
                try:
                    secured = self.env[
                        "llm.knowledge.chunk"
                    ].llm_secure_semantic_search(
                        query=clean_query,
                        collection=collection,
                        resource_limit=limit,
                        similarity_cutoff=similarity_cutoff,
                        source_model=source_model,
                        source_domain=combined_source_domain,
                        source_options=source_options,
                    )
                    ordered_matches = []
                    for item in secured["results"]:
                        resource = item["chunk"].sudo().resource_id
                        if resource.res_model == source_model:
                            ordered_matches.append(
                                {
                                    "res_id": resource.res_id,
                                    "score": float(item["score"]),
                                    "excerpt": (item["chunk"].content or "")[:300],
                                }
                            )
                    ordered_ids = [m["res_id"] for m in ordered_matches]
                    readable = (
                        Model.search([("id", "in", ordered_ids)])
                        if ordered_ids
                        else Model.browse()
                    )
                    by_id = {rec.id: rec for rec in readable}
                    seen = set()
                    for m in ordered_matches:
                        rid = m["res_id"]
                        if rid in by_id and rid not in seen:
                            seen.add(rid)
                            semantic_items.append(
                                {
                                    "key": rid,
                                    "tie_id": rid,
                                    "record": by_id[rid],
                                    "semantic_score": m["score"],
                                    "excerpt": m["excerpt"],
                                }
                            )
                except (AccessError, ValidationError):
                    raise
                except Exception as exc:
                    if search_mode == "semantic":
                        raise
                    _logger.warning(
                        "Hybrid source semantic branch degraded to lexical for %s: %s",
                        source_model,
                        exc,
                    )
                    degraded = True
                    semantic_error = str(exc)

        if search_mode == "semantic":
            fused = self._fuse_candidates([], semantic_items, limit)
        elif search_mode == "keyword":
            fused = self._fuse_candidates(lexical_items, [], limit)
        elif search_mode == "domain":
            fused = self._fuse_candidates(lexical_items, [], limit)
            for entry in fused:
                entry["match_type"] = "domain"
        else:
            fused = self._fuse_candidates(lexical_items, semantic_items, limit)

        return {
            "search_mode": search_mode,
            "results": fused,
            "status": "degraded" if degraded else "ok",
            "degraded": degraded,
            "semantic_error": semantic_error,
            "validated_domain": validated_domain,
        }
