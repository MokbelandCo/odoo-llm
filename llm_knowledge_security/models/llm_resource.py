from collections import defaultdict

from odoo import api, models
from odoo.exceptions import AccessError
from odoo.fields import Domain

from .common import AUTHORIZATION_GUARD


_SOURCE_AUTH_BATCH_SIZE = 1000


class LLMResource(models.Model):
    _inherit = "llm.resource"

    def _llm_source_index_fields(self, source_record):
        scope = self.sudo().security_scope
        if hasattr(source_record, "llm_knowledge_index_fields"):
            return list(source_record.llm_knowledge_index_fields(scope))
        return ["display_name"]

    def _llm_source_authorized_records(self):
        """Return resources whose live source record, fields, and adapter allow read.

        Checks are batched and grouped by source model and evaluated as the
        actual requesting user (never sudo). No authorization decision is
        cached across requests.
        """
        if not self or self.env.su:
            return self
        existing_sudo = self.sudo().exists()
        if not existing_sudo:
            return self.env["llm.resource"]

        rows = existing_sudo.read(["res_model", "res_id", "security_scope"])
        by_model = defaultdict(list)
        for row in rows:
            res_model = row["res_model"]
            res_id = row["res_id"]
            if res_model and res_id and res_id > 0:
                by_model[res_model].append((row["id"], res_id, row["security_scope"]))

        use_default_fields_helper = (
            type(self)._llm_source_index_fields is LLMResource._llm_source_index_fields
        )
        permitted_ids = set()
        for model_name, items in by_model.items():
            if model_name not in self.env:
                continue
            source_model = self.env[model_name]
            try:
                source_model.check_access("read")
            except AccessError:
                continue

            distinct_source_ids = list({res_id for _rid, res_id, _scope in items})
            readable_by_id = {}
            access_failed = False
            for start in range(0, len(distinct_source_ids), _SOURCE_AUTH_BATCH_SIZE):
                batch_ids = distinct_source_ids[start : start + _SOURCE_AUTH_BATCH_SIZE]
                try:
                    readable = source_model.search([("id", "in", batch_ids)])
                except AccessError:
                    access_failed = True
                    break
                for rec in readable:
                    readable_by_id[rec.id] = rec
            if access_failed or not readable_by_id:
                continue

            has_fields_hook = hasattr(source_model, "llm_knowledge_index_fields")
            has_resource_hook = hasattr(source_model, "llm_knowledge_resource_allowed")
            field_access_cache = {}
            guarded_self = self.with_context(_llm_authorization_guard=AUTHORIZATION_GUARD)

            for resource_id, res_id, scope in items:
                source_record = readable_by_id.get(res_id)
                if not source_record:
                    continue
                try:
                    if use_default_fields_helper:
                        if has_fields_hook:
                            field_names = list(
                                source_record.llm_knowledge_index_fields(scope)
                            )
                        else:
                            field_names = ["display_name"]
                    else:
                        field_names = guarded_self.browse(
                            resource_id
                        )._llm_source_index_fields(source_record)

                    fields_key = tuple(field_names)
                    fields_ok = field_access_cache.get(fields_key)
                    if fields_ok is None:
                        if any(fname not in source_model._fields for fname in field_names):
                            fields_ok = False
                        elif field_names:
                            try:
                                if hasattr(source_model, "_check_field_access"):
                                    for fname in field_names:
                                        source_model._check_field_access(
                                            source_model._fields[fname], "read"
                                        )
                                else:
                                    source_model.check_field_access_rights(
                                        "read", field_names
                                    )
                                fields_ok = True
                            except (AccessError, KeyError):
                                fields_ok = False
                        else:
                            fields_ok = True
                        field_access_cache[fields_key] = fields_ok

                    if not fields_ok:
                        continue
                    if has_resource_hook:
                        resource = self.browse(resource_id)
                        if not source_record.llm_knowledge_resource_allowed(resource):
                            continue
                    permitted_ids.add(resource_id)
                except (AccessError, KeyError):
                    continue

        if not permitted_ids:
            return self.env["llm.resource"]
        return self.browse([rid for rid in self.ids if rid in permitted_ids])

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

        self.env["llm.resource"].flush_model(["collection_ids", "owner_id"])
        self.env.cr.execute(
            """
            SELECT resource_id, collection_id
            FROM llm_knowledge_resource_collection_rel
            WHERE resource_id IN %s
            """,
            (tuple(source_permitted.ids),),
        )
        col_ids_by_res = defaultdict(set)
        all_col_ids = set()
        for res_id, col_id in self.env.cr.fetchall():
            col_ids_by_res[res_id].add(col_id)
            all_col_ids.add(col_id)

        allowed_collection_ids = (
            set(
                collection_model.browse(list(all_col_ids))
                ._llm_collection_policy_authorized()
                .ids
            )
            if all_col_ids
            else set()
        )

        unassigned_ids = [
            rid for rid in source_permitted.ids if not col_ids_by_res.get(rid)
        ]
        owner_by_res = {}
        if unassigned_ids and not is_external:
            for row in (
                self.env["llm.resource"]
                .sudo()
                .browse(unassigned_ids)
                .read(["owner_id"])
            ):
                owner_val = row["owner_id"]
                owner_by_res[row["id"]] = owner_val[0] if owner_val else False

        current_uid = self.env.user.id
        permitted_ids = []
        for rid in source_permitted.ids:
            col_ids = col_ids_by_res.get(rid)
            if not col_ids:
                # Standalone unassigned content is owner-private for internal users only.
                if not is_external and owner_by_res.get(rid) == current_uid:
                    permitted_ids.append(rid)
                continue
            if col_ids & allowed_collection_ids:
                permitted_ids.append(rid)
        return self.browse(permitted_ids)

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
