from collections import defaultdict

from odoo import api, models
from odoo.exceptions import AccessError
from odoo.fields import Domain

from .common import AUTHORIZATION_GUARD


class LLMResource(models.Model):
    _inherit = "llm.resource"

    def _llm_source_index_fields(self, source_record):
        scope = self.sudo().security_scope
        if hasattr(source_record, "llm_knowledge_index_fields"):
            return list(source_record.llm_knowledge_index_fields(scope))
        return ["display_name"]

    def _llm_source_authorized_records(self):
        """Return resources whose live source record, fields, and adapter allow read.

        Checks are grouped by source model and evaluated as the actual requesting
        user (never sudo). No authorization decision is cached across requests.
        """
        if not self or self.env.su:
            return self
        by_model = defaultdict(lambda: self.env["llm.resource"])
        res_id_by_resource = {}
        for resource in self:
            res_sudo = resource.sudo()
            if not res_sudo.exists():
                continue
            if res_sudo.res_model and res_sudo.res_id and res_sudo.res_id > 0:
                by_model[res_sudo.res_model] |= resource
                res_id_by_resource[resource.id] = res_sudo.res_id

        permitted = self.env["llm.resource"]
        for model_name, resources in by_model.items():
            if model_name not in self.env:
                continue
            source_model = self.env[model_name]
            try:
                source_model.check_access("read")
                source_ids = list({res_id_by_resource[r.id] for r in resources})
                readable = source_model.search([("id", "in", source_ids)])
            except AccessError:
                continue
            readable_by_id = {record.id: record for record in readable}
            for resource in resources:
                source_record = readable_by_id.get(res_id_by_resource[resource.id])
                if not source_record:
                    continue
                try:
                    field_names = resource.with_context(
                        _llm_authorization_guard=AUTHORIZATION_GUARD
                    )._llm_source_index_fields(source_record)
                    if any(fname not in source_model._fields for fname in field_names):
                        continue
                    if field_names:
                        source_model.check_field_access_rights("read", field_names)
                    if (
                        hasattr(source_record, "llm_knowledge_resource_allowed")
                        and not source_record.llm_knowledge_resource_allowed(resource)
                    ):
                        continue
                    permitted |= resource
                except (AccessError, KeyError):
                    continue
        return permitted

    def _llm_authorized_records(self):
        """Return resources whose live source AND collection policy allow read."""
        if not self or self.env.su:
            return self
        collection_model = self.env["llm.knowledge.collection"]
        collection_model._llm_validate_company_context()
        is_external = collection_model._llm_is_external_user()

        source_permitted = self._llm_source_authorized_records()
        if not source_permitted:
            return source_permitted

        all_collections = source_permitted.sudo().mapped("collection_ids")
        allowed_collection_ids = (
            set(
                all_collections.with_env(self.env)
                ._llm_collection_policy_authorized()
                .ids
            )
            if all_collections
            else set()
        )

        permitted = self.env["llm.resource"]
        for resource in source_permitted:
            res_sudo = resource.sudo()
            col_ids = set(res_sudo.collection_ids.ids)
            if not col_ids:
                # Standalone unassigned content is owner-private for internal users only.
                if not is_external and res_sudo.owner_id == self.env.user:
                    permitted |= resource
                continue
            if col_ids & allowed_collection_ids:
                permitted |= resource
        return permitted

    def _llm_check_source_access(self):
        if self.env.su:
            return True
        self.check_access("read")
        self.env["llm.knowledge.collection"]._llm_validate_company_context()
        if not self:
            return True
        if set(self._llm_authorized_records().ids) != set(self.ids):
            raise AccessError("You do not have access to this knowledge resource.")
        return True

    @api.model
    def search(self, domain, offset=0, limit=None, order=None):
        guarded = self.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD)
        if self.env.su:
            return super(LLMResource, guarded).search_fetch(
                domain, [], offset=offset, limit=limit, order=order
            )
        self.env["llm.knowledge.collection"]._llm_validate_company_context()
        candidates = super(LLMResource, guarded).search_fetch(
            domain, [], order=order
        )
        authorized = candidates._llm_authorized_records()
        end = offset + limit if limit else None
        return authorized[offset:end]

    @api.model
    def search_count(self, domain, limit=None):
        if self.env.su:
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
        if self.env.su:
            return super().name_search(name, args=args, operator=operator, limit=limit)
        domain = list(args or [])
        if name:
            domain = list(Domain.AND([[(self._rec_name, operator, name)], domain]))
        records = self.search(domain, limit=limit)
        guarded = records.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD)
        return [(record.id, record.display_name) for record in guarded]

    def read(self, fields=None, load="_classic_read"):
        self._llm_check_source_access()
        return super(
            LLMResource,
            self.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD),
        ).read(fields=fields, load=load)

    def export_data(self, fields_to_export):
        self._llm_check_source_access()
        return super().export_data(fields_to_export)

    def _check_access(self, operation):
        result = super()._check_access(operation)
        if result is not None:
            return result
        if (
            operation == "read"
            and self
            and not self.env.su
            and self.env.context.get("_llm_authorization_guard")
            is not AUTHORIZATION_GUARD
        ):
            try:
                self.with_context(
                    _llm_authorization_guard=AUTHORIZATION_GUARD
                )._llm_check_source_access()
            except AccessError as exc:
                return self, lambda exc=exc: exc
        return None

    def _fetch_query(self, query, fields):
        records = super()._fetch_query(query, fields)
        if (
            not self.env.su
            and self.env.context.get("_llm_authorization_guard")
            is not AUTHORIZATION_GUARD
        ):
            records.with_context(
                _llm_authorization_guard=AUTHORIZATION_GUARD
            )._llm_check_source_access()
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
        if not self.env.su:
            domain = list(domain) + [("id", "in", self.search(domain).ids or [0])]
        return super(
            LLMResource,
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
