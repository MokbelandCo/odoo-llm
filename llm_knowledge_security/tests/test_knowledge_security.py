from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged


@tagged("llm_knowledge_security", "post_install", "-at_install")
class TestKnowledgeSecurity(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.internal_group = cls.env.ref("base.group_user")
        cls.portal_group = cls.env.ref("base.group_portal")
        cls.public_user = cls.env.ref("base.public_user")
        cls.llm_manager_group = cls.env.ref("llm.group_llm_manager")

        cls.company_a = cls.env.company
        cls.company_b = cls.env["res.company"].create({"name": "Knowledge Co B"})

        cls.owner_user = cls.env["res.users"].create(
            {
                "name": "Knowledge Owner User",
                "login": "knowledge-owner@example.com",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [(6, 0, cls.internal_group.ids)],
            }
        )
        cls.other_user = cls.env["res.users"].create(
            {
                "name": "Knowledge Other User",
                "login": "knowledge-other@example.com",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [(6, 0, cls.internal_group.ids)],
            }
        )
        cls.manager_user = cls.env["res.users"].create(
            {
                "name": "Knowledge LLM Manager",
                "login": "knowledge-manager@example.com",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [
                    (6, 0, [cls.internal_group.id, cls.llm_manager_group.id])
                ],
            }
        )
        cls.portal_user = cls.env["res.users"].create(
            {
                "name": "Knowledge Portal User A",
                "login": "knowledge-portal-a@example.com",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [(6, 0, cls.portal_group.ids)],
            }
        )
        cls.portal_user_b = cls.env["res.users"].create(
            {
                "name": "Knowledge Portal User B",
                "login": "knowledge-portal-b@example.com",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [(6, 0, cls.portal_group.ids)],
            }
        )

        provider_services = cls.env["llm.provider"]._get_available_services()
        if provider_services:
            provider_service = provider_services[0][0]
            cls.provider = cls.env["llm.provider"].create(
                {
                    "name": "Test Knowledge Provider",
                    "service": provider_service,
                }
            )
        else:
            with patch.object(
                type(cls.env["llm.provider"]),
                "_get_available_services",
                return_value=[("test_dummy", "Test Dummy")],
            ):
                cls.provider = cls.env["llm.provider"].create(
                    {
                        "name": "Test Knowledge Provider",
                        "service": "test_dummy",
                    }
                )
        cls.embedding_model = cls.env["llm.model"].create(
            {
                "name": "Test Embedding Model",
                "provider_id": cls.provider.id,
                "model_use": "embedding",
            }
        )
        store_services = cls.env["llm.store"]._get_available_services()
        pgvector_service = next(
            (service for service, _label in store_services if service == "pgvector"),
            None,
        )
        if pgvector_service:
            cls.store = cls.env["llm.store"].create(
                {
                    "name": "Test Knowledge Store",
                    "service": pgvector_service,
                }
            )
        else:
            with patch.object(
                type(cls.env["llm.store"]),
                "_get_available_services",
                return_value=[("test_dummy", "Test Dummy")],
            ):
                cls.store = cls.env["llm.store"].create(
                    {
                        "name": "Test Knowledge Store",
                        "service": "test_dummy",
                    }
                )
        cls.partner_model_id = cls.env["ir.model"]._get_id("res.partner")

    def _create_collection(self, name, **kwargs):
        vals = {
            "name": name,
            "embedding_model_id": self.embedding_model.id,
            "store_id": self.store.id,
        }
        vals.update(kwargs)
        if self.store.service == "test_dummy":
            with patch.object(
                type(self.store), "collection_exists", return_value=True
            ), patch.object(
                type(self.store), "create_collection", return_value=True
            ):
                return self.env["llm.knowledge.collection"].create(vals)
        return self.env["llm.knowledge.collection"].create(vals)

    def _create_resource(self, source, owner=None, collections=None, **kwargs):
        vals = {
            "name": source.display_name,
            "model_id": self.env["ir.model"]._get_id(source._name),
            "res_id": source.id,
            "owner_id": (owner or self.env.user).id,
            "content": f"Indexed content for {source.display_name}",
        }
        if collections:
            vals["collection_ids"] = [(6, 0, collections.ids)]
        vals.update(kwargs)
        return self.env["llm.resource"].create(vals)

    def _grant_portal_tool_read(self, tool_names):
        self.env["ir.model.access"].create(
            {
                "name": "test.llm.tool.portal.read",
                "model_id": self.env["ir.model"]._get_id("llm.tool"),
                "group_id": self.portal_group.id,
                "perm_read": True,
                "perm_write": False,
                "perm_create": False,
                "perm_unlink": False,
            }
        )
        self.env["ir.rule"].create(
            {
                "name": "Test Portal Tool Rule",
                "model_id": self.env["ir.model"]._get_id("llm.tool"),
                "domain_force": f"[('name', 'in', {tool_names!r})]",
                "groups": [(4, self.portal_group.id)],
                "perm_read": True,
            }
        )

    def _create_chunk(self, resource, content="Chunk text", sequence=10):
        return self.env["llm.knowledge.chunk"].create(
            {
                "resource_id": resource.id,
                "sequence": sequence,
                "content": content,
            }
        )

    def test_unassigned_resource_is_owner_private_and_deleted_source_denies(self):
        source = self.env["res.partner"].create({"name": "Private source"})
        resource = self._create_resource(source, owner=self.owner_user)
        chunk = self._create_chunk(resource, content="Private standalone chunk")

        self.assertEqual(
            resource.with_user(self.owner_user)._llm_authorized_records().ids,
            resource.ids,
        )
        self.assertFalse(resource.with_user(self.other_user)._llm_authorized_records())
        self.assertFalse(resource.with_user(self.portal_user)._llm_authorized_records())
        self.assertFalse(resource.with_user(self.public_user)._llm_authorized_records())
        self.assertFalse(
            self.env["llm.resource"]
            .with_user(self.other_user)
            .search_fetch([("id", "=", resource.id)], ["name"])
        )
        with self.assertRaises(AccessError):
            chunk.with_user(self.portal_user).read(["content"])

        source.unlink()
        self.assertFalse(resource.with_user(self.owner_user)._llm_authorized_records())
        with self.assertRaises(AccessError):
            resource.with_user(self.owner_user).read(["name"])

    def test_exact_missing_count_batches_and_incomplete_indicator(self):
        col = self._create_collection("Batch Collection")
        sources = self.env["res.partner"].create(
            [{"name": f"Candidate {index}"} for index in range(65)]
        )
        resources = self.env["llm.resource"].create(
            [
                {
                    "name": source.display_name,
                    "model_id": self.partner_model_id,
                    "res_id": source.id,
                    "collection_ids": [(6, 0, col.ids)],
                }
                for source in sources
            ]
        )
        chunks = self.env["llm.knowledge.chunk"].create(
            [
                {
                    "resource_id": resource.id,
                    "sequence": 10,
                    "content": f"candidate {index}",
                }
                for index, resource in enumerate(resources)
            ]
        )
        allowed = chunks[:38] | chunks[50:59] | chunks[62:65]
        calls = []

        def fake_search_vectors(self_col, query_vector, limit=10, filter=None, **kwargs):
            calls.append(limit)
            start = kwargs.get("offset", 0)
            stop = start + limit
            return [
                {"id": chunk.id, "score": 1.0 - index / 1000}
                for index, chunk in enumerate(chunks[start:stop], start=start)
            ]

        with patch.object(
            type(col), "search_vectors", autospec=True, side_effect=fake_search_vectors
        ), patch.object(
            type(self.embedding_model), "embedding", return_value=[[0.1, 0.2]]
        ):
            result = (
                self.env["llm.knowledge.chunk"]
                .with_user(self.owner_user)
                .llm_secure_semantic_search(
                    "query",
                    col.with_user(self.owner_user),
                    resource_limit=50,
                    domain=[("id", "in", allowed.ids)],
                    max_candidates=100,
                )
            )
            self.assertEqual(calls, [50, 12, 3])
            self.assertEqual(len(result["results"]), 50)
            self.assertFalse(result["incomplete"])

            # Work limit hit -> incomplete=True, never fills with unauthorized chunks
            calls.clear()
            limited = (
                self.env["llm.knowledge.chunk"]
                .with_user(self.owner_user)
                .llm_secure_semantic_search(
                    "query",
                    col.with_user(self.owner_user),
                    resource_limit=50,
                    domain=[("id", "in", chunks[:5].ids)],
                    max_candidates=20,
                )
            )
            self.assertEqual(len(limited["results"]), 5)
            self.assertTrue(limited["incomplete"])

    def test_portal_and_public_readonly_acls_and_no_config_access(self):
        col = self._create_collection("RO Check Collection")
        source = self.env["res.partner"].create({"name": "RO Check Partner"})
        res = self._create_resource(source, collections=col)
        chunk = self._create_chunk(res)

        for ext_user in (self.portal_user, self.public_user):
            for model_name in (
                "llm.knowledge.collection",
                "llm.resource",
                "llm.knowledge.chunk",
                "llm.knowledge.security.tools",
            ):
                model = self.env[model_name].with_user(ext_user)
                self.assertTrue(model.check_access_rights("read", raise_exception=False))
                self.assertFalse(model.check_access_rights("create", raise_exception=False))
                self.assertFalse(model.check_access_rights("write", raise_exception=False))
                self.assertFalse(model.check_access_rights("unlink", raise_exception=False))

            # Explicit write/create/unlink attempts raise AccessError
            with self.assertRaises(AccessError):
                self.env["llm.knowledge.collection"].with_user(ext_user).create(
                    {
                        "name": "Illegal",
                        "embedding_model_id": self.embedding_model.id,
                        "store_id": self.store.id,
                    }
                )
            with self.assertRaises(AccessError):
                col.with_user(ext_user).write({"name": "Hacked"})
            with self.assertRaises(AccessError):
                col.with_user(ext_user).unlink()
            with self.assertRaises(AccessError):
                res.with_user(ext_user).write({"name": "Hacked"})
            with self.assertRaises(AccessError):
                chunk.with_user(ext_user).write({"content": "Hacked"})

            # No provider / model / store / sync job / domain config privileges
            for restricted_model in (
                "llm.provider",
                "llm.model",
                "llm.store",
                "llm.knowledge.domain",
                "llm.knowledge.sync.job",
            ):
                self.assertFalse(
                    self.env[restricted_model]
                    .with_user(ext_user)
                    .check_access_rights("read", raise_exception=False)
                )

    def test_empty_and_unauthorized_collections_hidden_from_external_users(self):
        empty_col = self._create_collection(
            "Secret Empty Internal Collection",
            description="Internal secret roadmap",
        )
        partner = self.env["res.partner"].create({"name": "Internal Partner"})
        internal_col = self._create_collection(
            "Internal Only Partner Collection",
            description="Staff directory",
        )
        res = self._create_resource(partner, collections=internal_col)
        chunk = self._create_chunk(res, content="Internal partner secret")

        for ext_user in (self.portal_user, self.public_user):
            col_model = self.env["llm.knowledge.collection"].with_user(ext_user)
            self.assertFalse(col_model.llm_discover())
            self.assertFalse(col_model.search([]))
            self.assertEqual(col_model.search_count([]), 0)
            self.assertFalse(col_model.name_search("Secret"))
            self.assertFalse(col_model.read_group([], ["name"], ["name"]))

            with self.assertRaises(AccessError):
                empty_col.with_user(ext_user).read(["name", "description"])
            with self.assertRaises(AccessError):
                internal_col.with_user(ext_user).read(["name", "description"])
            with self.assertRaises(AccessError):
                res.with_user(ext_user).read(["name", "content"])
            with self.assertRaises(AccessError):
                chunk.with_user(ext_user).read(["content"])

            # Discovery tools return empty list without exception
            tools_model = self.env["llm.knowledge.security.tools"].with_user(ext_user)
            listed = tools_model.knowledge_collection_list()
            self.assertEqual(listed, {"count": 0, "collections": []})
            searched = tools_model.knowledge_collection_search(query="Secret")
            self.assertEqual(
                searched, {"query": "Secret", "count": 0, "collections": []}
            )

        # Retriever schema does not leak unauthorized collection names or IDs
        retriever = self.env["llm.tool"].search(
            [("implementation", "=", "knowledge_retriever")], limit=1
        )
        if retriever:
            self._grant_portal_tool_read(["knowledge_retriever"])
            schema = retriever.with_user(self.portal_user).get_input_schema()
            desc = schema["properties"]["collection_id"]["description"]
            self.assertNotIn("Secret Empty Internal Collection", desc)
            self.assertNotIn("Internal Only Partner Collection", desc)
            self.assertNotIn(str(empty_col.id), desc)
            self.assertIn("Available collections: None", desc)
            with self.assertRaises(AccessError):
                retriever.with_user(self.portal_user).knowledge_retriever_execute(
                    query="secret",
                    collection_id=internal_col.id,
                )

    def test_company_group_forged_context_spoofing_and_competing_rule(self):
        partner = self.env["res.partner"].create({"name": "Shared Partner"})
        col_company_b = self._create_collection(
            "Company B Collection", company_id=self.company_b.id
        )
        res_b = self._create_resource(partner, collections=col_company_b)
        chunk_b = self._create_chunk(res_b, content="Company B secret")

        col_restricted_group = self._create_collection(
            "Manager Only Collection",
            allowed_group_ids=[(6, 0, self.llm_manager_group.ids)],
        )
        res_g = self._create_resource(
            partner, collections=col_restricted_group, security_scope="group_restricted"
        )

        # Cross-company denied for owner_user (who only has company_a)
        self.assertFalse(
            self.env["llm.knowledge.collection"]
            .with_user(self.owner_user)
            .search([("id", "=", col_company_b.id)])
        )
        with self.assertRaises(AccessError):
            res_b.with_user(self.owner_user).read(["content"])
        with self.assertRaises(AccessError):
            chunk_b.with_user(self.owner_user).read(["content"])

        # Forged allowed_company_ids raises AccessError
        forged_ctx = {"allowed_company_ids": [self.company_b.id]}
        with self.assertRaises(AccessError):
            self.env["llm.knowledge.collection"].with_user(
                self.owner_user
            ).with_context(**forged_ctx).search([])
        with self.assertRaises(AccessError):
            self.env["llm.knowledge.collection"].with_user(
                self.owner_user
            ).with_context(**forged_ctx).llm_discover()
        with self.assertRaises(AccessError):
            self.env["llm.knowledge.security.tools"].with_user(
                self.owner_user
            ).knowledge_collection_list(company_id=self.company_b.id)

        # Context spoofing of _llm_authorization_guard cannot bypass checks
        for spoof in (True, "1", object()):
            with self.assertRaises(AccessError):
                res_g.with_user(self.owner_user).with_context(
                    _llm_authorization_guard=spoof
                ).read(["content"])

        # Permissive competing group ir.rule cannot bypass global rule or dynamic checks
        self.env["ir.rule"].create(
            {
                "name": "Permissive Competing Test Rule",
                "model_id": self.env["ir.model"]._get_id("llm.knowledge.collection"),
                "domain_force": "[(1, '=', 1)]",
                "groups": [(4, self.internal_group.id), (4, self.portal_group.id)],
                "perm_read": True,
            }
        )
        self.assertFalse(
            self.env["llm.knowledge.collection"]
            .with_user(self.owner_user)
            .search([("id", "in", [col_company_b.id, col_restricted_group.id])])
        )
        self.assertFalse(
            self.env["llm.knowledge.collection"]
            .with_user(self.portal_user)
            .search([("id", "in", [col_company_b.id, col_restricted_group.id])])
        )

    def test_collection_a_membership_and_multiple_collections_and_attachment(self):
        # Portal user can read their own partner record in standard Odoo
        own_partner = self.portal_user.partner_id
        other_partner = self.env["res.partner"].create({"name": "Forbidden Partner"})

        col_a = self._create_collection("Collection A")
        col_b = self._create_collection("Collection B")

        res_own_a = self._create_resource(own_partner, collections=col_a)
        chunk_own_a = self._create_chunk(res_own_a, content="Own partner in A")

        res_own_b = self._create_resource(
            own_partner, collections=col_b, security_scope="scope_b"
        )
        chunk_own_b = self._create_chunk(res_own_b, content="Own partner in B")

        # Forbidden source linked to BOTH collections: multiple collections cannot override source denial
        res_other_both = self._create_resource(
            other_partner, collections=(col_a | col_b)
        )
        chunk_other = self._create_chunk(res_other_both, content="Forbidden content")

        # Copied attachment linked to forbidden resource
        att = self.env["ir.attachment"].create(
            {
                "name": "secret.txt",
                "res_model": "llm.resource",
                "res_id": res_other_both.id,
                "raw": b"secret attachment",
            }
        )
        with self.assertRaises(AccessError):
            att.with_user(self.portal_user).read(["datas"])

        # Portal user cannot read forbidden resource/chunk even though col_a is accessible
        with self.assertRaises(AccessError):
            res_other_both.with_user(self.portal_user).read(["content"])
        with self.assertRaises(AccessError):
            chunk_other.with_user(self.portal_user).read(["content"])
        with self.assertRaises(AccessError):
            chunk_other.with_user(self.portal_user).export_data(["content"])

        # Collection A semantic search must reject stale chunk from Collection B
        def fake_search_vectors(self_col, query_vector, limit=10, filter=None, **kwargs):
            if kwargs.get("offset", 0) > 0:
                return []
            return [
                {"id": chunk_other.id, "score": 0.99},
                {"id": chunk_own_b.id, "score": 0.95},
                {"id": chunk_own_a.id, "score": 0.90},
            ]

        with patch.object(
            type(col_a), "search_vectors", autospec=True, side_effect=fake_search_vectors
        ), patch.object(
            type(self.embedding_model), "embedding", return_value=[[0.1, 0.2]]
        ):
            secured = (
                self.env["llm.knowledge.chunk"]
                .with_user(self.portal_user)
                .llm_secure_semantic_search(
                    "partner",
                    col_a.with_user(self.portal_user),
                    resource_limit=5,
                )
            )
            returned_ids = [item["chunk"].id for item in secured["results"]]
            self.assertEqual(returned_ids, [chunk_own_a.id])

    def test_source_field_and_adapter_restrictions(self):
        own_partner = self.portal_user.partner_id
        col = self._create_collection("Adapter Test Collection")
        res = self._create_resource(own_partner, collections=col)
        chunk = self._create_chunk(res, content="Adapter chunk")

        # Baseline: portal user can read their own partner resource
        self.assertEqual(
            res.with_user(self.portal_user).read(["name"])[0]["id"], res.id
        )

        # Adapter hook returning False immediately denies read & cached re-read
        with patch.object(
            type(own_partner),
            "llm_knowledge_resource_allowed",
            create=True,
            return_value=False,
        ):
            with self.assertRaises(AccessError):
                res.with_user(self.portal_user).read(["content"])
            with self.assertRaises(AccessError):
                chunk.with_user(self.portal_user).read(["content"])

        # Narrower indexed field check: field restricted to base.group_system denies non-system user
        partner_field = self.env["res.partner"]._fields["comment"]
        orig_groups = partner_field.groups
        try:
            partner_field.groups = "base.group_system"
            with patch.object(
                type(own_partner),
                "llm_knowledge_index_fields",
                create=True,
                return_value=["comment"],
            ):
                with self.assertRaises(AccessError):
                    res.with_user(self.portal_user).read(["content"])
                with self.assertRaises(AccessError):
                    res.with_user(self.owner_user).read(["content"])
        finally:
            partner_field.groups = orig_groups

    def test_mh_knowledgebase_version_language_and_immediate_revocation(self):
        if "mh_knowledgebase.article.translation" not in self.env:
            self.skipTest("mh_knowledgebase not installed")

        kb_user_group = self.env.ref("mh_knowledgebase.group_mh_knowledgebase_user")
        kb_manager_group = self.env.ref("mh_knowledgebase.group_mh_knowledgebase_manager")
        kb_reader = self.env["res.users"].create(
            {
                "name": "KB Internal Reader",
                "login": "kb-reader@example.com",
                "company_id": self.company_a.id,
                "company_ids": [(6, 0, [self.company_a.id])],
                "groups_id": [(6, 0, [self.internal_group.id, kb_user_group.id])],
            }
        )
        kb_manager = self.env["res.users"].create(
            {
                "name": "KB Content Manager",
                "login": "kb-manager@example.com",
                "company_id": self.company_a.id,
                "company_ids": [(6, 0, [self.company_a.id])],
                "groups_id": [(6, 0, [self.internal_group.id, kb_manager_group.id])],
            }
        )

        base_article_vals = {}
        if "mh_knowledgebase.category" in self.env:
            category = self.env["mh_knowledgebase.category"].create({"name": "Help Docs"})
            base_article_vals["category_id"] = category.id
        kb_group = self.env["mh_knowledgebase.group"].create(
            {"name": "VIP Portal Group", "user_ids": [(4, self.portal_user.id)]}
        )

        # 1. Public article: published v1 + draft v2
        art_pub = self.env["mh_knowledgebase.article"].create(
            {**base_article_vals, "name": "Public Guide", "access_mode": "public"}
        )
        v_pub = art_pub.version_ids[:1]
        t_pub = v_pub.translation_ids[:1]
        t_pub.write({"title": "Public Guide Published", "body": "<p>Public info</p>"})
        v_pub.action_publish()

        v_pub_draft = self.env["mh_knowledgebase.article.version"].create(
            {"article_id": art_pub.id, "name": "v2 draft", "state": "draft"}
        )
        t_pub_draft = self.env["mh_knowledgebase.article.translation"].create(
            {
                "version_id": v_pub_draft.id,
                "lang": "en_US",
                "title": "Public Guide Draft",
                "body": "<p>Unpublished draft</p>",
            }
        )

        # 2. Internal-only published article
        art_int = self.env["mh_knowledgebase.article"].create(
            {**base_article_vals, "name": "Internal SOP", "access_mode": "internal"}
        )
        v_int = art_int.version_ids[:1]
        t_int = v_int.translation_ids[:1]
        t_int.write({"title": "Internal SOP", "body": "<p>Staff only</p>"})
        v_int.action_publish()

        # 3. Restricted published article assigned to portal_user (not portal_user_b)
        art_res = self.env["mh_knowledgebase.article"].create(
            {
                **base_article_vals,
                "name": "VIP Guide",
                "access_mode": "restricted",
                "kb_group_ids": [(6, 0, kb_group.ids)],
            }
        )
        v_res = art_res.version_ids[:1]
        t_res = v_res.translation_ids[:1]
        t_res.write({"title": "VIP Guide", "body": "<p>VIP portal info</p>"})
        v_res.action_publish()

        kb_col = self._create_collection("MH Knowledge Base")
        r_pub = self._create_resource(t_pub, collections=kb_col)
        r_pub_draft = self._create_resource(t_pub_draft, collections=kb_col)
        r_int = self._create_resource(t_int, collections=kb_col)
        r_res = self._create_resource(t_res, collections=kb_col)

        c_pub = self._create_chunk(r_pub, content="Public info")
        c_pub_draft = self._create_chunk(r_pub_draft, content="Unpublished draft")
        c_int = self._create_chunk(r_int, content="Staff only")
        c_res = self._create_chunk(r_res, content="VIP portal info")

        # Public user: ONLY published public translation
        self.assertEqual(
            self.env["llm.resource"].with_user(self.public_user).search([("id", "in", (r_pub | r_pub_draft | r_int | r_res).ids)]).ids,
            [r_pub.id],
        )
        self.assertEqual(c_pub.with_user(self.public_user).read(["content"])[0]["content"], "Public info")
        with self.assertRaises(AccessError):
            c_pub_draft.with_user(self.public_user).read(["content"])
        with self.assertRaises(AccessError):
            c_int.with_user(self.public_user).read(["content"])
        with self.assertRaises(AccessError):
            c_res.with_user(self.public_user).read(["content"])

        # Portal user A (assigned to VIP group): published public + restricted
        self.assertEqual(
            set(self.env["llm.resource"].with_user(self.portal_user).search([("id", "in", (r_pub | r_pub_draft | r_int | r_res).ids)]).ids),
            {r_pub.id, r_res.id},
        )
        # Portal user B (not assigned): published public only
        self.assertEqual(
            self.env["llm.resource"].with_user(self.portal_user_b).search([("id", "in", (r_pub | r_pub_draft | r_int | r_res).ids)]).ids,
            [r_pub.id],
        )
        # Internal KB reader: published public + internal (no draft, no unassigned restricted)
        self.assertEqual(
            set(self.env["llm.resource"].with_user(kb_reader).search([("id", "in", (r_pub | r_pub_draft | r_int | r_res).ids)]).ids),
            {r_pub.id, r_int.id},
        )
        # KB manager: all including draft
        self.assertEqual(
            set(self.env["llm.resource"].with_user(kb_manager).search([("id", "in", (r_pub | r_pub_draft | r_int | r_res).ids)]).ids),
            {r_pub.id, r_pub_draft.id, r_int.id, r_res.id},
        )

        # Immediate revocation without reindex: remove portal_user from VIP group
        kb_group.write({"user_ids": [(3, self.portal_user.id)]})
        with self.assertRaises(AccessError):
            r_res.with_user(self.portal_user).read(["content"])
        with self.assertRaises(AccessError):
            c_res.with_user(self.portal_user).read(["content"])

    def test_portal_mcp_tools_list_and_retriever_execution(self):
        if "llm.mcp.server.config" not in self.env:
            self.skipTest("llm_mcp_server not installed")

        # Grant temporary read-only llm.tool ACL to portal in test to mirror portal MCP endpoint
        self.env["ir.model.access"].create(
            {
                "name": "test.llm.tool.portal.read",
                "model_id": self.env["ir.model"]._get_id("llm.tool"),
                "group_id": self.portal_group.id,
                "perm_read": True,
                "perm_write": False,
                "perm_create": False,
                "perm_unlink": False,
            }
        )
        self.env["ir.rule"].create(
            {
                "name": "Test Portal Tool Rule",
                "model_id": self.env["ir.model"]._get_id("llm.tool"),
                "domain_force": "[('name', 'in', ['knowledge_retriever', 'knowledge_collection_list', 'knowledge_collection_search'])]",
                "groups": [(4, self.portal_group.id)],
                "perm_read": True,
            }
        )

        own_partner = self.portal_user.partner_id
        allowed_col = self._create_collection("Portal Allowed Collection")
        secret_col = self._create_collection("Secret Empty Collection")
        res = self._create_resource(own_partner, collections=allowed_col)
        chunk = self._create_chunk(res, content="Portal accessible content")

        tools = self.env["llm.tool"].search(
            [
                (
                    "name",
                    "in",
                    [
                        "knowledge_retriever",
                        "knowledge_collection_list",
                        "knowledge_collection_search",
                    ],
                )
            ]
        )
        config = self.env["llm.mcp.server.config"].create(
            {
                "name": "Portal Test MCP",
                "endpoint_path": "/mcp/portal-test-1778",
                "latest_protocol_version": "2025-11-25",
                "tool_mode": "selected",
                "tool_ids": [(6, 0, tools.ids)],
            }
        )

        # Portal user calls tools/list without AccessError and schema only includes allowed_col
        listed = (
            self.env["llm.tool"]
            .with_user(self.portal_user)
            .with_context(mcp_server_config_id=config.id)
            .get_mcp_tools_list()
        )
        tool_by_name = {t.name: t for t in listed.tools}
        self.assertIn("knowledge_collection_list", tool_by_name)
        self.assertIn("knowledge_collection_search", tool_by_name)
        if "knowledge_retriever" in tool_by_name:
            schema_desc = tool_by_name["knowledge_retriever"].inputSchema["properties"][
                "collection_id"
            ]["description"]
            self.assertIn("Portal Allowed Collection", schema_desc)
            self.assertNotIn("Secret Empty Collection", schema_desc)
            self.assertNotIn(str(secret_col.id), schema_desc)

        # Execute knowledge_collection_list via MCP
        list_call = (
            self.env["llm.tool"]
            .with_user(self.portal_user)
            .with_context(mcp_server_config_id=config.id)
            .execute_mcp_tool(params={"name": "knowledge_collection_list", "arguments": {}})
        )
        self.assertFalse(list_call.isError)
        self.assertIn("Portal Allowed Collection", list_call.content[0].text)
        self.assertNotIn("Secret Empty Collection", list_call.content[0].text)

        # Execute knowledge_retriever via MCP (mocking vector search)
        if "knowledge_retriever" in tool_by_name:
            def fake_search_vectors(self_col, query_vector, limit=10, filter=None, **kwargs):
                if kwargs.get("offset", 0) > 0:
                    return []
                return [{"id": chunk.id, "score": 0.92}]

            with patch.object(
                type(allowed_col),
                "search_vectors",
                autospec=True,
                side_effect=fake_search_vectors,
            ), patch.object(
                type(self.embedding_model), "embedding", return_value=[[0.1, 0.2]]
            ):
                ret_call = (
                    self.env["llm.tool"]
                    .with_user(self.portal_user)
                    .with_context(mcp_server_config_id=config.id)
                    .execute_mcp_tool(
                        params={
                            "name": "knowledge_retriever",
                            "arguments": {
                                "query": "accessible",
                                "collection_id": allowed_col.id,
                            },
                        }
                    )
                )
                self.assertFalse(ret_call.isError)
                self.assertIn("Portal accessible content", ret_call.content[0].text)

                # Forbidden collection fails safely without leaking its name
                bad_call = (
                    self.env["llm.tool"]
                    .with_user(self.portal_user)
                    .with_context(mcp_server_config_id=config.id)
                    .execute_mcp_tool(
                        params={
                            "name": "knowledge_retriever",
                            "arguments": {
                                "query": "secret",
                                "collection_id": secret_col.id,
                            },
                        }
                    )
                )
                self.assertTrue(bad_call.isError)
                self.assertNotIn("Secret Empty Collection", bad_call.content[0].text)

    def test_project_and_helpdesk_source_restrictions(self):
        col = self._create_collection("Support & Project Collection")
        if "project.task" in self.env:
            project = self.env["project.project"].create(
                {"name": "Internal Secret Project", "privacy_visibility": "employees"}
            )
            task = self.env["project.task"].create(
                {"name": "Confidential Task", "project_id": project.id}
            )
            res_task = self._create_resource(task, collections=col)
            chunk_task = self._create_chunk(res_task, content="Internal task notes")
            for ext_user in (self.portal_user, self.public_user):
                with self.assertRaises(AccessError):
                    res_task.with_user(ext_user).read(["content"])
                with self.assertRaises(AccessError):
                    chunk_task.with_user(ext_user).read(["content"])
                self.assertFalse(
                    self.env["llm.resource"]
                    .with_user(ext_user)
                    .search([("id", "=", res_task.id)])
                )

        if "mh.helpdesk.ticket" in self.env:
            team = self.env["mh.helpdesk.team"].create({"name": "Support Team"})
            ticket = self.env["mh.helpdesk.ticket"].create(
                {
                    "name": "Other Customer Ticket",
                    "team_id": team.id,
                    "partner_id": self.portal_user_b.partner_id.id,
                }
            )
            res_ticket = self._create_resource(ticket, collections=col)
            chunk_ticket = self._create_chunk(
                res_ticket, content="Customer B private ticket"
            )
            for ext_user in (self.portal_user, self.public_user):
                with self.assertRaises(AccessError):
                    res_ticket.with_user(ext_user).read(["content"])
                with self.assertRaises(AccessError):
                    chunk_ticket.with_user(ext_user).read(["content"])

    def test_chunk_count_decoupled_from_chunk_ids_and_query_budget(self):
        """Count-only reads never materialize chunk_ids and keep SQL queries bounded (MH-1854)."""
        col_empty = self._create_collection(
            "Count Empty", allowed_group_ids=[(6, 0, self.internal_group.ids)]
        )
        col_main = self._create_collection(
            "Count Main", allowed_group_ids=[(6, 0, self.internal_group.ids)]
        )
        col_shared = self._create_collection(
            "Count Shared", allowed_group_ids=[(6, 0, self.internal_group.ids)]
        )

        # Seed 60 resources in col_main (3 chunks each) and share 10 of them with col_shared.
        partners = self.env["res.partner"].create(
            [{"name": f"Budget Partner {i}"} for i in range(60)]
        )
        resources = []
        for idx, partner in enumerate(partners):
            cols = col_main | col_shared if idx < 10 else col_main
            res = self._create_resource(partner, collections=cols)
            for seq in range(1, 4):
                self._create_chunk(res, sequence=seq, content=f"Chunk {idx}-{seq}")
            resources.append(res)

        ColInternal = self.env["llm.knowledge.collection"].with_user(self.owner_user)
        target_ids = [col_empty.id, col_main.id, col_shared.id]

        # 1. Assert count-only web_search_read NEVER calls _compute_chunk_ids.
        self.env.invalidate_all()
        with patch.object(
            type(ColInternal),
            "_compute_chunk_ids",
            side_effect=AssertionError("Count-only read must not compute chunk_ids"),
        ):
            sql_queries = 0
            orig_execute = self.env.cr.execute

            def counting_execute(*args, **kwargs):
                nonlocal sql_queries
                sql_queries += 1
                return orig_execute(*args, **kwargs)

            self.env.cr.execute = counting_execute
            try:
                result = ColInternal.web_search_read(
                    domain=[("id", "in", target_ids)],
                    specification={
                        "name": {},
                        "resource_count": {},
                        "chunk_count": {},
                    },
                    limit=80,
                )
            finally:
                self.env.cr.execute = orig_execute

        by_name = {row["name"]: row for row in result["records"]}
        self.assertEqual(by_name["Count Empty"]["resource_count"], 0)
        self.assertEqual(by_name["Count Empty"]["chunk_count"], 0)
        self.assertEqual(by_name["Count Main"]["resource_count"], 60)
        self.assertEqual(by_name["Count Main"]["chunk_count"], 180)
        self.assertEqual(by_name["Count Shared"]["resource_count"], 10)
        self.assertEqual(by_name["Count Shared"]["chunk_count"], 30)
        # Bounded/batched SQL budget: well below 1 query per resource (60 resources).
        self.assertLess(sql_queries, 45, f"Expected batched queries, got {sql_queries}")

        # 2. Explicit chunk_ids access still works accurately.
        self.env.invalidate_all()
        self.assertEqual(len(col_shared.with_user(self.owner_user).chunk_ids), 30)

        # 3. Live mutation: removing a resource and deleting a chunk immediately updates counts.
        with patch.object(type(self.store), "collection_exists", return_value=False):
            col_shared.sudo().write({"resource_ids": [(3, resources[0].id)]})
        resources[1].chunk_ids[:1].sudo().unlink()
        self.env.invalidate_all()
        self.assertEqual(col_shared.with_user(self.owner_user).resource_count, 9)
        self.assertEqual(col_shared.with_user(self.owner_user).chunk_count, 26)

        # 4. Immediate permission revocation drops unauthorized counts without reindex.
        col_shared.sudo().write({"allowed_group_ids": [(6, 0, [self.llm_manager_group.id])]})
        self.env.invalidate_all()
        self.assertEqual(
            col_shared.with_user(self.owner_user)._get_collection_chunk_counts().get(col_shared.id, 0),
            0,
        )

    def test_early_exit_discovery_large_and_mostly_inaccessible(self):
        """Discovery uses early exit without false negatives and preserves deterministic order (MH-1854)."""
        # Create a collection with 80 resources where ONLY the last resource is readable by portal_user.
        col_needle = self._create_collection(
            "AAA Needle Collection",
            allowed_group_ids=[(6, 0, (self.internal_group | self.portal_group).ids)],
        )
        col_denied = self._create_collection(
            "AAB All Denied Collection",
            allowed_group_ids=[(6, 0, (self.internal_group | self.portal_group).ids)],
        )
        col_empty = self._create_collection(
            "AAC Empty Internal Collection",
            allowed_group_ids=[(6, 0, (self.internal_group | self.portal_group).ids)],
        )

        # 79 denied records (other partners in company_a: readable by internal owner_user, denied to portal) + 1 readable record (portal's own partner).
        denied_partners = self.env["res.partner"].sudo().create(
            [{"name": f"Denied Partner {idx}", "company_id": self.company_a.id} for idx in range(79)]
        )
        for partner_rec in denied_partners:
            self._create_resource(partner_rec, collections=col_needle | col_denied)
        self._create_resource(self.portal_user.partner_id, collections=col_needle)

        # Portal discovery finds col_needle (no false negative across batches) and hides col_denied & col_empty.
        discovered = (
            self.env["llm.knowledge.collection"]
            .with_user(self.portal_user)
            .llm_discover(query="AA", limit=50)
        )
        names = [item["name"] for item in discovered]
        self.assertEqual(names, ["AAA Needle Collection"])

        # Internal discovery keeps empty collections and preserves deterministic name ordering + pagination.
        internal_page_1 = (
            self.env["llm.knowledge.collection"]
            .with_user(self.owner_user)
            .llm_discover(query="AA", offset=0, limit=2)
        )
        internal_page_2 = (
            self.env["llm.knowledge.collection"]
            .with_user(self.owner_user)
            .llm_discover(query="AA", offset=2, limit=2)
        )
        self.assertEqual(
            [item["name"] for item in internal_page_1],
            ["AAA Needle Collection", "AAB All Denied Collection"],
        )
        self.assertEqual(
            [item["name"] for item in internal_page_2],
            ["AAC Empty Internal Collection"],
        )
