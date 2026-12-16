from collections import defaultdict

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Domain

from .common import AUTHORIZATION_GUARD

_DISCOVERY_EXISTENCE_BATCH_SIZE = 64


class LLMKnowledgeCollection(models.Model):
    _inherit = "llm.knowledge.collection"

    allowed_group_ids = fields.Many2many(
        "res.groups",
        "llm_knowledge_collection_group_rel",
        "collection_id",
        "group_id",
        string="Allowed Groups",
        help="Users must belong to at least one selected group. Empty adds no group restriction.",
    )
    company_id = fields.Many2one(
        "res.company",
        index=True,
        help="Empty collections are shared, but remain subject to group and source access.",
    )
    managed_key = fields.Char(
        index="btree_not_null",
        copy=False,
        help="Stable integration identity. Do not derive this value from the collection name.",
    )
    source_model_id = fields.Many2one("ir.model", ondelete="cascade", index=True)
    source_res_id = fields.Integer(index=True)

    _managed_key_unique = models.Constraint(
        'UNIQUE(managed_key)',
        'A managed knowledge collection already exists for this source.',
    )

    @api.model
    def _llm_security_bypass(self):
        # Context is caller-controlled over RPC and must never be an authorization bypass.
        return self.env.su

    @api.model
    def _llm_is_external_user(self):
        return not self.env.su and not self.env.user.has_group("base.group_user")

    @api.model
    def _llm_validate_company_context(self):
        raw_requested = self.env.context.get("allowed_company_ids")
        if raw_requested:
            permitted = set(self.env.user.company_ids.ids)
            for company_id in raw_requested:
                if (
                    isinstance(company_id, bool)
                    or not isinstance(company_id, int)
                    or company_id not in permitted
                ):
                    raise AccessError("The requested company context is not permitted.")
        return self.env.companies

    @api.model
    def _llm_collection_access_domain(self):
        companies = self._llm_validate_company_context()
        group_ids = self.env.user.all_group_ids.ids
        group_domain = [
            "|",
            ("allowed_group_ids", "=", False),
            ("allowed_group_ids", "in", group_ids or [0]),
        ]
        company_domain = [
            "|",
            ("company_id", "=", False),
            ("company_id", "in", companies.ids or [0]),
        ]
        domains = [group_domain, company_domain]
        if self._llm_is_external_user():
            domains.append([("active", "=", True)])
        return list(Domain.AND(domains))

    def _llm_collection_policy_authorized(self):
        """Filter collections by group, validated company, active (external), and source link."""
        if not self or self._llm_security_bypass():
            return self
        companies = set(self._llm_validate_company_context().ids)
        user_group_ids = set(self.env.user.all_group_ids.ids)
        is_external = self._llm_is_external_user()

        existing_sudo = self.sudo().exists()
        if not existing_sudo:
            return self.env["llm.knowledge.collection"]
        existing_sudo.fetch(
            ["active", "company_id", "allowed_group_ids", "source_model_id", "source_res_id"]
        )

        policy_ok_ids = set()
        by_model = {}
        for col_sudo in existing_sudo:
            if is_external and not col_sudo.active:
                continue
            if col_sudo.company_id and col_sudo.company_id.id not in companies:
                continue
            allowed_groups = set(col_sudo.allowed_group_ids.ids)
            if allowed_groups and not (allowed_groups & user_group_ids):
                continue
            has_model = bool(col_sudo.source_model_id)
            has_res_id = bool(col_sudo.source_res_id and col_sudo.source_res_id > 0)
            if has_model != has_res_id:
                # Broken/half-populated source link: deny by default.
                continue
            if not has_model:
                policy_ok_ids.add(col_sudo.id)
                continue
            model_name = col_sudo.source_model_id.model
            by_model.setdefault(model_name, []).append(
                (col_sudo.id, col_sudo.source_res_id)
            )

        for model_name, items in by_model.items():
            if model_name not in self.env:
                continue
            source_model = self.env[model_name]
            try:
                source_model.check_access("read")
                records = source_model.search(
                    [("id", "in", list({res_id for _col_id, res_id in items}))]
                )
            except AccessError:
                continue
            readable_ids = set(records.ids)
            for col_id, res_id in items:
                if res_id in readable_ids:
                    policy_ok_ids.add(col_id)

        if not policy_ok_ids:
            return self.env["llm.knowledge.collection"]
        return self.browse([cid for cid in self.ids if cid in policy_ok_ids])

    def _llm_collection_resource_links(self):
        """Return ``{collection_id: [resource_id, ...]}`` via a single SQL query."""
        links = defaultdict(list)
        if not self:
            return links
        self.env["llm.knowledge.collection"].flush_model(["resource_ids"])
        self.env.cr.execute(
            """
            SELECT collection_id, resource_id
            FROM llm_knowledge_resource_collection_rel
            WHERE collection_id IN %s
            ORDER BY collection_id, resource_id
            """,
            (tuple(self.ids),),
        )
        for col_id, res_id in self.env.cr.fetchall():
            links[col_id].append(res_id)
        return links

    def _llm_filter_collections_with_authorized_resource(
        self, include_empty=False, batch_size=_DISCOVERY_EXISTENCE_BATCH_SIZE
    ):
        """Keep collections with at least one source-authorized resource using early exit.

        When ``include_empty`` is True (internal discovery), collections with no
        resources are kept; when False (external visibility), empty collections
        are excluded. Preserves the deterministic ordering of ``self``.
        """
        if not self or self._llm_security_bypass():
            return self
        links = self._llm_collection_resource_links()
        visible_ids = set()
        pending = {}
        for col_id in self.ids:
            res_ids = links.get(col_id)
            if not res_ids:
                if include_empty:
                    visible_ids.add(col_id)
            else:
                pending[col_id] = (res_ids, 0)

        checked_authorized = set()
        checked_denied = set()
        Resource = self.env["llm.resource"]

        while pending:
            batch_res_ids = []
            batch_res_set = set()
            # Collect a bounded batch of unchecked resource IDs across pending collections.
            for col_id in list(pending):
                res_ids, cursor = pending[col_id]
                # First check if any already-known authorized resource resolves this collection.
                resolved = False
                collected = 0
                while cursor < len(res_ids) and collected < batch_size:
                    rid = res_ids[cursor]
                    cursor += 1
                    if rid in checked_authorized:
                        visible_ids.add(col_id)
                        del pending[col_id]
                        resolved = True
                        break
                    if rid in checked_denied:
                        continue
                    if rid not in batch_res_set:
                        batch_res_set.add(rid)
                        batch_res_ids.append(rid)
                    collected += 1
                if not resolved:
                    if cursor >= len(res_ids):
                        pending[col_id] = (res_ids, cursor)
                    else:
                        pending[col_id] = (res_ids, cursor)

            if batch_res_ids:
                newly_authorized = set(
                    Resource.browse(batch_res_ids)._llm_source_authorized_records().ids
                )
                checked_authorized.update(newly_authorized)
                checked_denied.update(batch_res_set - newly_authorized)

            # Resolve or retire pending collections after evaluating the batch.
            for col_id in list(pending):
                res_ids, cursor = pending[col_id]
                if any(rid in checked_authorized for rid in res_ids[:cursor]):
                    visible_ids.add(col_id)
                    del pending[col_id]
                elif cursor >= len(res_ids):
                    del pending[col_id]

        if not visible_ids:
            return self.env["llm.knowledge.collection"]
        return self.browse([cid for cid in self.ids if cid in visible_ids])

    def _llm_authorized_collections(self):
        """Return collections authorized for the requesting user.

        For external (portal/public) users, empty collections or collections
        without at least one live source-authorized resource are also denied
        so internal/unpopulated collection metadata is never disclosed.
        """
        if not self or self._llm_security_bypass():
            return self
        permitted = self._llm_collection_policy_authorized()
        if not permitted or not self._llm_is_external_user():
            return permitted
        return permitted._llm_filter_collections_with_authorized_resource(
            include_empty=False
        )

    def _llm_authorized_collection_resource_map(self):
        """Return ``(links_by_col, authorized_res_ids)`` for persisted authorized collections."""
        real = self.filtered(lambda r: isinstance(r.id, int))
        if not real or not self.env["llm.resource"].has_access("read"):
            return {}, set()
        authorized_cols = real._llm_collection_policy_authorized()
        if not authorized_cols:
            return {}, set()
        links = authorized_cols._llm_collection_resource_links()
        all_res_ids = list({rid for rids in links.values() for rid in rids})
        if not all_res_ids:
            return links, set()
        authorized_res_ids = set(
            self.env["llm.resource"]
            .browse(all_res_ids)
            ._llm_source_authorized_records()
            .ids
        )
        return links, authorized_res_ids

    def _get_collection_resource_counts(self):
        if self._llm_security_bypass():
            return super()._get_collection_resource_counts()
        counts = {}
        real = self.filtered(lambda r: isinstance(r.id, int))
        for record in self - real:
            counts[record.id] = len(record.resource_ids)
        if not real:
            return counts
        links, authorized_res_ids = real._llm_authorized_collection_resource_map()
        if not authorized_res_ids:
            return counts
        for col_id, res_ids in links.items():
            counts[col_id] = sum(1 for rid in set(res_ids) if rid in authorized_res_ids)
        return counts

    def _get_collection_chunk_counts(self):
        if self._llm_security_bypass():
            return super()._get_collection_chunk_counts()
        counts = {}
        real = self.filtered(lambda r: isinstance(r.id, int))
        for record in self - real:
            counts[record.id] = len(record.resource_ids.mapped("chunk_ids"))
        if not real or not self.env["llm.knowledge.chunk"].has_access("read"):
            return counts
        links, authorized_res_ids = real._llm_authorized_collection_resource_map()
        if not authorized_res_ids:
            return counts
        self.env["llm.knowledge.chunk"].flush_model(["resource_id"])
        self.env.cr.execute(
            """
            SELECT resource_id, COUNT(id)
            FROM llm_knowledge_chunk
            WHERE resource_id IN %s
            GROUP BY resource_id
            """,
            (tuple(authorized_res_ids),),
        )
        chunk_counts_by_res = dict(self.env.cr.fetchall())
        for col_id, res_ids in links.items():
            counts[col_id] = sum(
                chunk_counts_by_res.get(rid, 0)
                for rid in set(res_ids)
                if rid in authorized_res_ids
            )
        return counts

    def _llm_check_collection_access(self):
        if self._llm_security_bypass():
            return True
        self.check_access("read")
        self._llm_validate_company_context()
        if not self:
            return True
        allowed = self._llm_authorized_collections()
        if set(allowed.ids) != set(self.ids):
            raise AccessError("You do not have access to this knowledge collection.")
        return True

    @api.model
    def search(self, domain, offset=0, limit=None, order=None):
        guarded = self.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD)
        if not self._llm_security_bypass():
            domain = list(Domain.AND([domain, self._llm_collection_access_domain()]))
            candidates = super(LLMKnowledgeCollection, guarded).search_fetch(
                domain, [], order=order
            )
            authorized = candidates._llm_authorized_collections()
            end = offset + limit if limit else None
            return authorized[offset:end]
        return super(LLMKnowledgeCollection, guarded).search_fetch(
            domain, [], offset=offset, limit=limit, order=order
        )

    @api.model
    def search_count(self, domain, limit=None):
        if self._llm_security_bypass():
            return super().search_count(domain, limit=limit)
        return len(self.search(domain, limit=limit))

    @api.model
    def search_fetch(
        self,
        domain,
        field_names=None,
        offset=0,
        limit=None,
        order=None,
    ):
        records = self.search(domain, offset=offset, limit=limit, order=order)
        if field_names:
            records.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD).fetch(
                field_names
            )
        return records

    @api.model
    def name_search(self, name="", args=None, operator="ilike", limit=100):
        if self._llm_security_bypass():
            return super().name_search(name, args=args, operator=operator, limit=limit)
        domain = list(args or [])
        if name:
            domain = list(Domain.AND([[(self._rec_name, operator, name)], domain]))
        records = self.search(domain, limit=limit)
        guarded = records.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD)
        return [(record.id, record.display_name) for record in guarded]

    def read(self, fields=None, load="_classic_read"):
        self._llm_check_collection_access()
        return super(
            LLMKnowledgeCollection,
            self.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD),
        ).read(fields=fields, load=load)

    def export_data(self, fields_to_export):
        self._llm_check_collection_access()
        return super().export_data(fields_to_export)

    def _check_access(self, operation):
        result = super()._check_access(operation)
        if result is not None:
            return result
        if (
            operation == "read"
            and self
            and not self._llm_security_bypass()
            and self.env.context.get("_llm_authorization_guard")
            is not AUTHORIZATION_GUARD
        ):
            try:
                self.with_context(
                    _llm_authorization_guard=AUTHORIZATION_GUARD
                )._llm_check_collection_access()
            except AccessError as exc:
                return self, lambda exc=exc: exc
        return None

    def _fetch_query(self, query, fields):
        records = super()._fetch_query(query, fields)
        if (
            not self._llm_security_bypass()
            and self.env.context.get("_llm_authorization_guard")
            is not AUTHORIZATION_GUARD
        ):
            records.with_context(
                _llm_authorization_guard=AUTHORIZATION_GUARD
            )._llm_check_collection_access()
        return records

    @api.model
    def _read_group(
        self,
        domain,
        groupby=(),
        aggregates=(),
        having=(),
        offset=0,
        limit=None,
        order=None,
    ):
        if not self._llm_security_bypass():
            domain = list(domain) + [("id", "in", self.search(domain).ids or [0])]
        return super(
            LLMKnowledgeCollection,
            self.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD),
        )._read_group(
            domain,
            groupby,
            aggregates,
            having,
            offset,
            limit,
            order,
        )

    def search_vectors(self, query_vector, limit=10, filter=None, **kwargs):
        self.ensure_one()
        if self.env.su:
            return super().search_vectors(
                query_vector,
                limit=limit,
                filter=filter,
                **kwargs,
            )
        self._llm_check_collection_access()
        offset = max(0, int(kwargs.get("offset", 0)))
        secured = self.env["llm.knowledge.chunk"].llm_secure_semantic_search(
            query=None,
            query_vector=query_vector,
            collection=self,
            resource_limit=offset + limit,
            similarity_cutoff=kwargs.get("min_similarity", 0.5),
            domain=filter if isinstance(filter, (list, tuple)) else None,
        )
        return [
            {
                "id": item["chunk"].id,
                "score": item["score"],
                "metadata": {},
            }
            for item in secured["results"][offset : offset + limit]
        ]

    @api.constrains("company_id")
    def _check_managed_company(self):
        for collection in self:
            if (
                collection.company_id
                and collection.company_id not in self.env.user.company_ids
                and not self._llm_security_bypass()
            ):
                raise ValidationError("You cannot assign an unavailable company.")

    @api.model
    def llm_discover(self, query=None, company_id=None, offset=0, limit=50):
        self.check_access("read")
        companies = self._llm_validate_company_context()
        limit = max(1, min(int(limit or 50), 100))
        offset = max(0, int(offset or 0))
        domain = [("active", "=", True)]
        if query:
            domain = list(Domain.AND(
                [
                    domain,
                    ["|", ("name", "ilike", query), ("description", "ilike", query)],
                ]
            ))
        if company_id is not None:
            if company_id and company_id not in companies.ids:
                raise AccessError("The requested company is not permitted.")
            domain.append(("company_id", "=", company_id or False))
        collections = self.search(domain, order="name, id")
        if self._llm_is_external_user():
            visible = collections
        else:
            visible = collections._llm_filter_collections_with_authorized_resource(
                include_empty=True
            )
        page = visible[offset : offset + limit]
        validated_company_ids = set(companies.ids)
        results = []
        for item in page:
            item_sudo = item.sudo()
            col_company = item_sudo.company_id
            company_name = (
                col_company.name
                if col_company and col_company.id in validated_company_ids
                else None
            )
            results.append(
                {
                    "id": item.id,
                    "name": item_sudo.name,
                    "description": item_sudo.description or "",
                    "company_id": col_company.id if col_company else None,
                    "company_name": company_name,
                }
            )
        return results

    @api.model
    def llm_get_or_create_managed(self, key, name, company=None, source=None):
        collection = self.sudo().search([("managed_key", "=", key)], limit=1)
        values = {"name": name, "company_id": company.id if company else False}
        if source:
            values.update(
                {
                    "source_model_id": self.env["ir.model"]._get_id(source._name),
                    "source_res_id": source.id,
                }
            )
        if collection:
            collection.write(values)
            return collection
        parameters = self.env["ir.config_parameter"].sudo()
        model_id = int(
            parameters.get_param(
                "llm_knowledge_security.default_embedding_model_id", "0"
            )
        )
        store_id = int(
            parameters.get_param("llm_knowledge_security.default_store_id", "0")
        )
        if not model_id or not store_id:
            raise UserError(
                "Configure the default knowledge embedding model and vector store."
            )
        values.update(
            {
                "managed_key": key,
                "embedding_model_id": model_id,
                "store_id": store_id,
            }
        )
        return self.sudo().create(values)
