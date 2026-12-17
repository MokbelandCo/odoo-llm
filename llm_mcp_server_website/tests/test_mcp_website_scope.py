import ast
import json
import secrets
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install", "llm_mcp_server_website")
class TestMCPWebsiteScope(HttpCase):
    """End-to-end HTTP MCP + website scoping tests (MH-1853)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company_a = cls.env.company
        cls.company_b = cls.env["res.company"].sudo().create({"name": "MCP Scope Co B"})

        cls.site_a = cls.env["website"].sudo().search(
            [("company_id", "=", cls.company_a.id)], limit=1
        )
        if not cls.site_a:
            cls.site_a = cls.env["website"].sudo().create(
                {
                    "name": "MCP Site A",
                    "domain": "mcp-site-a.example",
                    "company_id": cls.company_a.id,
                }
            )
        cls.site_b = cls.env["website"].sudo().create(
            {
                "name": "MCP Site B",
                "domain": "mcp-site-b.example",
                "company_id": cls.company_b.id,
            }
        )

        cls.portal_group = cls.env.ref("base.group_portal")
        cls.internal_group = cls.env.ref("base.group_user")
        cls.llm_manager_group = cls.env.ref("llm.group_llm_manager")

        cls.portal_user = cls.env["res.users"].sudo().create(
            {
                "name": "MCP Portal User",
                "login": "mcp_website_portal@example.com",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [(6, 0, cls.portal_group.ids)],
            }
        )
        cls.portal_no_access = cls.env["res.users"].sudo().create(
            {
                "name": "MCP Portal No Access",
                "login": "mcp_website_portal_empty@example.com",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [(6, 0, cls.portal_group.ids)],
            }
        )
        cls.mcp_admin_a = cls.env["res.users"].sudo().create(
            {
                "name": "MCP Admin Co A",
                "login": "mcp_admin_co_a@example.com",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [(6, 0, [cls.internal_group.id, cls.llm_manager_group.id])],
            }
        )

        # Ensure portal users can read llm.tool (mirrors mh_portal_handoff_mcp's ACL)
        tool_model = cls.env["ir.model"].sudo().search([("model", "=", "llm.tool")], limit=1)
        existing_portal_acl = cls.env["ir.model.access"].sudo().search(
            [("model_id", "=", tool_model.id), ("group_id", "=", cls.portal_group.id), ("perm_read", "=", True)],
            limit=1,
        )
        if not existing_portal_acl:
            cls.env["ir.model.access"].sudo().create(
                {
                    "name": "llm.tool.portal.read.test",
                    "model_id": tool_model.id,
                    "group_id": cls.portal_group.id,
                    "perm_read": True,
                }
            )

        cls.mcp_config = cls.env["llm.mcp.server.config"].sudo().create(
            {
                "name": "Portal Website Scope MCP",
                "endpoint_path": "/mcp/portal-site-test",
                "latest_protocol_version": "2025-11-25",
                "mode": "stateful",
                "authentication_policy": "protected",
                "oauth_enabled": True,
                "allow_api_key": False,
                "tool_mode": "all",
                "website_id": False,
            }
        )

        # Provision an OAuth 2.1 client & token for portal_user on /mcp/portal-site-test.
        cls.oauth_client = cls.env["llm.mcp.oauth.client"].sudo().create(
            {
                "name": "MCP Website Scope Test Client",
                "client_id": f"mcp_site_client_{secrets.token_hex(6)}",
                "redirect_uris": ["https://client.example/callback"],
                "token_endpoint_auth_method": "none",
            }
        )

    def _mint_oauth_token(self, target_user, config=None):
        config = config or self.mcp_config
        token_value = f"mcp_at_{secrets.token_hex(16)}"
        self.env["llm.mcp.oauth.token"].sudo().create(
            {
                "client_id": self.oauth_client.id,
                "user_id": target_user.id,
                "access_token": token_value,
                "resource": config.get_mcp_server_url(),
                "scope": "mcp:tools",
                "expires": fields.Datetime.now() + timedelta(hours=1),
            }
        )
        return token_value

    def _mcp_post(self, token, method, params=None, session_id=None, req_id=1, path=None):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if req_id is not None:
            body["id"] = req_id
        resp = self.url_open(
            path or self.mcp_config.endpoint_path,
            data=json.dumps(body),
            headers=headers,
            allow_redirects=False,
        )
        return resp

    def _open_mcp_session(self, token, path=None):
        init_resp = self._mcp_post(
            token,
            "initialize",
            params={
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
            req_id=1,
            path=path,
        )
        self.assertEqual(init_resp.status_code, 200, init_resp.text)
        session_id = init_resp.headers.get("Mcp-Session-Id")
        self.assertTrue(session_id)
        notif_resp = self._mcp_post(
            token,
            "notifications/initialized",
            session_id=session_id,
            req_id=None,
            path=path,
        )
        self.assertEqual(notif_resp.status_code, 202, notif_resp.text)
        return session_id

    def test_01_admin_website_validation_and_deleted_website_fail_closed(self):
        """Website scope validates admin company access and fails closed on deleted websites."""
        # Admin limited to company_a can assign site_a but not site_b (company_b).
        config_as_admin = self.env["llm.mcp.server.config"].with_user(
            self.mcp_admin_a
        ).browse(self.mcp_config.id)
        config_as_admin.write({"website_id": self.site_a.id})
        self.assertEqual(self.mcp_config.website_id, self.site_a)
        with self.assertRaises(AccessError):
            config_as_admin.write({"website_id": self.site_b.id})

        # Unsetting website_id returns explicit website_id=False in execution context.
        self.mcp_config.sudo().write({"website_id": False})
        ctx = self.mcp_config._get_mcp_execution_context()
        self.assertEqual(ctx["website_id"], False)

        # Valid website_id is injected.
        self.mcp_config.sudo().write({"website_id": self.site_a.id})
        ctx = self.mcp_config._get_mcp_execution_context()
        self.assertEqual(ctx["website_id"], self.site_a.id)

        # Dangling/invalid website_id must raise UserError instead of broadening scope.
        with patch.object(
            type(self.env["website"]),
            "exists",
            return_value=self.env["website"].browse(),
        ):
            with self.assertRaises(UserError):
                self.mcp_config._get_mcp_execution_context()

    def test_02_portal_mcp_http_knowledge_discovery_and_website_scoping(self):
        """Actual HTTP MCP session for portal user across no-site, site A, and site B."""
        if (
            "mh_knowledgebase.article" not in self.env
            or "llm.knowledge.collection" not in self.env
        ):
            self.skipTest("mh_knowledgebase and llm_knowledge_security required")

        # Create KB access groups.
        kb_group = self.env["mh_knowledgebase.group"].sudo().create(
            {
                "name": "Portal EHR Docs",
                "user_ids": [(6, 0, [self.portal_user.id])],
            }
        )
        other_kb_group = self.env["mh_knowledgebase.group"].sudo().create(
            {"name": "Other Restricted Docs"}
        )

        Article = self.env["mh_knowledgebase.article"].sudo()

        def make_article(name, access_mode="restricted", publish=True, **extra):
            vals = {"name": name, "access_mode": access_mode, **extra}
            art = Article.create(vals)
            ver = art.version_ids[:1]
            ver.translation_ids[:1].write({"title": name, "body": f"<p>{name} body</p>"})
            if publish:
                ver.action_publish()
            return art, ver.translation_ids[:1]

        art_a, tr_a = make_article(
            "Site A Restricted",
            kb_group_ids=[(6, 0, [kb_group.id])],
            website_ids=[(6, 0, [self.site_a.id])],
        )
        art_b, tr_b = make_article(
            "Site B Restricted",
            kb_group_ids=[(6, 0, [kb_group.id])],
            website_ids=[(6, 0, [self.site_b.id])],
        )
        art_comp_b, tr_comp_b = make_article(
            "Company B Restricted",
            kb_group_ids=[(6, 0, [kb_group.id])],
            company_ids=[(6, 0, [self.company_b.id])],
        )
        art_unrestricted, tr_unrestricted = make_article(
            "Unrestricted Restricted",
            kb_group_ids=[(6, 0, [kb_group.id])],
        )
        art_internal, tr_internal = make_article("Internal Secret", access_mode="internal")
        art_draft, tr_draft = make_article(
            "Draft Secret",
            publish=False,
            kb_group_ids=[(6, 0, [kb_group.id])],
        )
        art_other_grp, tr_other_grp = make_article(
            "Other Group Secret",
            kb_group_ids=[(6, 0, [other_kb_group.id])],
        )

        # Create embedding model & store for collections.
        Provider = self.env["llm.provider"].sudo()
        services = Provider._get_available_services()
        if services:
            provider = Provider.create({"name": "MCP Test Provider", "service": services[0][0]})
        else:
            with patch.object(
                type(Provider), "_get_available_services", return_value=[("dummy", "Dummy")]
            ):
                provider = Provider.create({"name": "MCP Test Provider", "service": "dummy"})
        emb_model = self.env["llm.model"].sudo().create(
            {
                "name": "MCP Test Embedding",
                "provider_id": provider.id,
                "model_use": "embedding",
            }
        )
        store_services = self.env["llm.store"]._get_available_services()
        store = self.env["llm.store"].sudo().create(
            {
                "name": "MCP Test Store",
                "service": store_services[0][0] if store_services else "pgvector",
            }
        )

        Col = self.env["llm.knowledge.collection"].sudo()
        with patch.object(type(Col), "_initialize_store", return_value=True):
            col_site_a = Col.create(
                {
                    "name": "Portal KB Site A",
                    "embedding_model_id": emb_model.id,
                    "store_id": store.id,
                    "allowed_group_ids": [(6, 0, [self.portal_group.id])],
                }
            )
            col_site_b = Col.create(
                {
                    "name": "Portal KB Site B",
                    "embedding_model_id": emb_model.id,
                    "store_id": store.id,
                    "allowed_group_ids": [(6, 0, [self.portal_group.id])],
                }
            )
            col_secret = Col.create(
                {
                    "name": "Internal Only Collection",
                    "embedding_model_id": emb_model.id,
                    "store_id": store.id,
                    "allowed_group_ids": [(6, 0, [self.internal_group.id])],
                }
            )

        tr_model_id = self.env["ir.model"]._get_id("mh_knowledgebase.article.translation")
        Res = self.env["llm.resource"].sudo()
        Chunk = self.env["llm.knowledge.chunk"].sudo()

        def link_tr(tr, col):
            res = Res.create(
                {
                    "name": tr.title,
                    "model_id": tr_model_id,
                    "res_id": tr.id,
                    "collection_ids": [(6, 0, [col.id])],
                    "state": "ready",
                }
            )
            Chunk.create({"resource_id": res.id, "sequence": 1, "content": f"Chunk {tr.title}"})
            return res

        link_tr(tr_a, col_site_a)
        link_tr(tr_unrestricted, col_site_a)
        link_tr(tr_b, col_site_b)
        link_tr(tr_comp_b, col_site_b)
        link_tr(tr_internal, col_secret)
        link_tr(tr_draft, col_site_a)
        link_tr(tr_other_grp, col_site_a)

        # Ensure external_url matches test server origin so canonical resource URI matches.
        self.mcp_config.sudo().write(
            {"external_url": self.base_url(), "website_id": False}
        )
        token_portal = self._mint_oauth_token(self.portal_user)
        token_empty = self._mint_oauth_token(self.portal_no_access)

        # Commit so HTTP requests from url_open see all test records.
        self.env.flush_all()

        # --- Case 1: No configured website (website_id=False) ---
        session_id = self._open_mcp_session(token_portal)
        list_tools_resp = self._mcp_post(
            token_portal, "tools/list", session_id=session_id, req_id=2
        )
        self.assertEqual(list_tools_resp.status_code, 200, list_tools_resp.text)
        tools_payload = list_tools_resp.json()
        self.assertNotIn("error", tools_payload)
        retriever_tool = next(
            (t for t in tools_payload["result"]["tools"] if t["name"] == "knowledge_retriever"),
            None,
        )
        if retriever_tool:
            col_desc = retriever_tool["inputSchema"]["properties"]["collection_id"]["description"]
            self.assertIn("Portal KB Site A", col_desc)
            self.assertIn("Portal KB Site B", col_desc)
            self.assertNotIn("Internal Only Collection", col_desc)

        col_list_resp = self._mcp_post(
            token_portal,
            "tools/call",
            params={"name": "knowledge_collection_list", "arguments": {"limit": 50}},
            session_id=session_id,
            req_id=3,
        )
        self.assertEqual(col_list_resp.status_code, 200, col_list_resp.text)
        col_list_data = col_list_resp.json()
        self.assertFalse(col_list_data["result"].get("isError"), col_list_data)
        text = col_list_data["result"]["content"][0]["text"]
        self.assertIn("Portal KB Site A", text)
        self.assertIn("Portal KB Site B", text)
        self.assertNotIn("Internal Only Collection", text)

        col_search_resp = self._mcp_post(
            token_portal,
            "tools/call",
            params={
                "name": "knowledge_collection_search",
                "arguments": {"query": "", "limit": 50},
            },
            session_id=session_id,
            req_id=4,
        )
        self.assertEqual(col_search_resp.status_code, 200, col_search_resp.text)
        col_search_data = col_search_resp.json()
        self.assertFalse(col_search_data["result"].get("isError"), col_search_data)
        self.assertIn("Portal KB Site A", col_search_data["result"]["content"][0]["text"])
        self.assertIn("Portal KB Site B", col_search_data["result"]["content"][0]["text"])

        # Portal user with no authorized collections gets empty result without error.
        empty_session = self._open_mcp_session(token_empty)
        empty_list_resp = self._mcp_post(
            token_empty,
            "tools/call",
            params={"name": "knowledge_collection_list", "arguments": {"limit": 50}},
            session_id=empty_session,
            req_id=2,
        )
        self.assertEqual(empty_list_resp.status_code, 200, empty_list_resp.text)
        empty_data = empty_list_resp.json()
        self.assertFalse(empty_data["result"].get("isError"), empty_data)
        self.assertNotIn("Portal KB Site A", empty_data["result"]["content"][0]["text"])

        # --- Case 2: Configured Website A ---
        self.mcp_config.sudo().write({"website_id": self.site_a.id})
        self.env.flush_all()

        col_list_a = self._mcp_post(
            token_portal,
            "tools/call",
            params={"name": "knowledge_collection_list", "arguments": {"limit": 50}},
            session_id=session_id,
            req_id=5,
        ).json()
        self.assertFalse(col_list_a["result"].get("isError"), col_list_a)
        text_a = col_list_a["result"]["content"][0]["text"]
        self.assertIn("Portal KB Site A", text_a)
        self.assertNotIn("Portal KB Site B", text_a)
        self.assertNotIn("Internal Only Collection", text_a)

        # Direct article lookup via mh_get_knowledge_article respects Site A scope.
        if "mh.knowledge.ai.tools" in self.env:
            get_a = self._mcp_post(
                token_portal,
                "tools/call",
                params={
                    "name": "mh_get_knowledge_article",
                    "arguments": {"article_id": art_a.id},
                },
                session_id=session_id,
                req_id=6,
            ).json()
            self.assertFalse(get_a["result"].get("isError"), get_a)
            self.assertIn("Site A Restricted", get_a["result"]["content"][0]["text"])

            get_b_denied = self._mcp_post(
                token_portal,
                "tools/call",
                params={
                    "name": "mh_get_knowledge_article",
                    "arguments": {"article_id": art_b.id},
                },
                session_id=session_id,
                req_id=7,
            ).json()
            self.assertTrue(get_b_denied["result"].get("isError"), get_b_denied)

            get_comp_b_denied = self._mcp_post(
                token_portal,
                "tools/call",
                params={
                    "name": "mh_get_knowledge_article",
                    "arguments": {"article_id": art_comp_b.id},
                },
                session_id=session_id,
                req_id=8,
            ).json()
            self.assertTrue(get_comp_b_denied["result"].get("isError"), get_comp_b_denied)

        # --- Case 3: Configured Website B (distinct website company) ---
        self.mcp_config.sudo().write({"website_id": self.site_b.id})
        self.env.flush_all()

        col_list_b = self._mcp_post(
            token_portal,
            "tools/call",
            params={"name": "knowledge_collection_list", "arguments": {"limit": 50}},
            session_id=session_id,
            req_id=9,
        ).json()
        self.assertFalse(col_list_b["result"].get("isError"), col_list_b)
        text_b = col_list_b["result"]["content"][0]["text"]
        # col_site_a has unrestricted article, so it stays visible; col_site_b is now visible!
        self.assertIn("Portal KB Site B", text_b)
        self.assertIn("Portal KB Site A", text_b)
        self.assertNotIn("Internal Only Collection", text_b)

        # Arbitrary caller context website_id injection is overridden by server config.
        injected_result = (
            self.env["llm.tool"]
            .with_user(self.portal_user)
            .with_context(
                mcp_server_config_id=self.mcp_config.id,
                website_id=self.site_a.id,
            )
            .execute_mcp_tool(
                params={"name": "knowledge_collection_list", "arguments": {"limit": 50}}
            )
        )
        self.assertFalse(injected_result.isError)
        # Server config is site_b, so Portal KB Site B MUST still appear (caller's site_a ignored).
        self.assertIn("Portal KB Site B", injected_result.content[0].text)

        # Cleanup test records committed during HTTP test.
        self.mcp_config.sudo().write({"website_id": False})
        self.env.flush_all()

    def test_03_portal_mcp_pgvector_semantic_retrieval_and_direct_article(self):
        """End-to-end authenticated HTTP MCP + real PGVector semantic retrieval (MH-1857)."""
        if (
            "mh_knowledgebase.article" not in self.env
            or "llm.knowledge.collection" not in self.env
            or "llm.knowledge.chunk.embedding" not in self.env
        ):
            self.skipTest(
                "mh_knowledgebase, llm_knowledge_security, and llm_pgvector required"
            )

        retriever_tool = self.env["llm.tool"].sudo().search(
            [("implementation", "=", "knowledge_retriever"), ("active", "=", True)],
            limit=1,
        )
        if not retriever_tool:
            retriever_tool = self.env["llm.tool"].sudo().create(
                {
                    "name": "knowledge_retriever",
                    "implementation": "knowledge_retriever",
                    "description": "Retrieve relevant knowledge chunks via semantic search",
                    "active": True,
                }
            )

        kb_group = self.env["mh_knowledgebase.group"].sudo().create(
            {
                "name": "Portal PGVector Docs",
                "user_ids": [(6, 0, [self.portal_user.id])],
            }
        )
        other_kb_group = self.env["mh_knowledgebase.group"].sudo().create(
            {"name": "Restricted Other PGVector Docs"}
        )

        Article = self.env["mh_knowledgebase.article"].sudo()

        def make_article(name, body_text, access_mode="restricted", publish=True, **extra):
            art = Article.create({"name": name, "access_mode": access_mode, **extra})
            ver = art.version_ids[:1]
            ver.translation_ids[:1].write({"title": name, "body": f"<p>{body_text}</p>"})
            if publish:
                ver.action_publish()
            return art, ver.translation_ids[:1]

        art_navis, tr_navis = make_article(
            "NAVIS-EX Synthetic Integration: Merge Duplicate Demo Records and Transfer Historical Scans",
            "Step-by-step synthetic guide to merge duplicate demo records and transfer historical scans in NAVIS-EX.",
            kb_group_ids=[(6, 0, [kb_group.id])],
            website_ids=[(6, 0, [self.site_a.id])],
        )
        art_site_b, tr_site_b = make_article(
            "NAVIS-EX Site B Only Synthetic Guide",
            "Site B synthetic guide for merging duplicate demo records and historical scans.",
            kb_group_ids=[(6, 0, [kb_group.id])],
            website_ids=[(6, 0, [self.site_b.id])],
        )
        art_internal, tr_internal = make_article(
            "NAVIS-EX Internal Secret Runbook",
            "Internal confidential notes about merging duplicate demo records and historical scans.",
            access_mode="internal",
        )
        art_draft, tr_draft = make_article(
            "NAVIS-EX Draft Unpublished Guide",
            "Unpublished draft about merging duplicate demo records and historical scans.",
            publish=False,
            kb_group_ids=[(6, 0, [kb_group.id])],
        )
        art_other_grp, tr_other_grp = make_article(
            "NAVIS-EX Other Group Guide",
            "Other group restricted notes about merging duplicate demo records and historical scans.",
            kb_group_ids=[(6, 0, [other_kb_group.id])],
        )

        Provider = self.env["llm.provider"].sudo()
        services = Provider._get_available_services()
        if services:
            provider = Provider.create({"name": "PGV MCP Provider", "service": services[0][0]})
        else:
            with patch.object(
                type(Provider), "_get_available_services", return_value=[("dummy", "Dummy")]
            ):
                provider = Provider.create({"name": "PGV MCP Provider", "service": "dummy"})

        emb_model = self.env["llm.model"].sudo().create(
            {
                "name": "pgv-mcp-embed-8d",
                "provider_id": provider.id,
                "model_use": "embedding",
            }
        )
        store = self.env["llm.store"].sudo().create(
            {
                "name": "PGV MCP Store",
                "service": "pgvector",
                "pgvector_index_method": "ivfflat",
            }
        )
        collection = self.env["llm.knowledge.collection"].sudo().create(
            {
                "name": "MH Knowledge Base (PGVector Test)",
                "store_id": store.id,
                "embedding_model_id": emb_model.id,
                "company_id": self.company_a.id,
            }
        )

        tr_model_id = self.env["ir.model"].sudo()._get_id(
            "mh_knowledgebase.article.translation"
        )
        Resource = self.env["llm.resource"].sudo()
        Chunk = self.env["llm.knowledge.chunk"].sudo()

        resources = Resource.browse()
        for tr_rec in (tr_navis, tr_site_b, tr_internal, tr_draft, tr_other_grp):
            res = Resource.create(
                {
                    "name": tr_rec.title,
                    "model_id": tr_model_id,
                    "res_id": tr_rec.id,
                    "state": "chunked",
                    "collection_ids": [(6, 0, [collection.id])],
                }
            )
            Chunk.create(
                {
                    "resource_id": res.id,
                    "sequence": 1,
                    "content": f"{tr_rec.title}\n{tr_rec.body}",
                }
            )
            resources |= res

        # Deterministic 8D semantic vector stub (all NAVIS-EX texts map near the query vector)
        navis_vec = [0.9, 0.2, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1]

        def _fake_embed(model_self, texts):
            if isinstance(texts, str):
                return [navis_vec]
            return [navis_vec for _ in texts]

        with patch.object(type(emb_model), "embedding", _fake_embed):
            embed_result = collection.embed_resources()
            self.assertTrue(embed_result["success"])
            self.assertEqual(embed_result["processed_resources"], 5)
            self.assertEqual(collection.vector_count, 5)
            self.assertTrue(all(r.state == "ready" for r in resources))

            # Verify real PostgreSQL NOT NULL embeddings exist
            self.env.cr.execute(
                """
                SELECT COUNT(*)
                FROM llm_knowledge_chunk_embedding
                WHERE embedding_model_id = %s AND embedding IS NOT NULL
                """,
                (emb_model.id,),
            )
            self.assertEqual(self.env.cr.fetchone()[0], 5)

            token_portal = self._mint_oauth_token(self.portal_user)
            self.mcp_config.sudo().write({"website_id": False})
            self.env.flush_all()
            session_id = self._open_mcp_session(token_portal)

            # --- Case 1: Headless / no-website (website_id = False) ---
            col_search = self._mcp_post(
                token_portal,
                "tools/call",
                params={
                    "name": "knowledge_collection_search",
                    "arguments": {"query": "MH Knowledge Base (PGVector Test)"},
                },
                session_id=session_id,
                req_id=20,
            ).json()
            self.assertFalse(col_search["result"].get("isError"), col_search)
            self.assertIn(
                "MH Knowledge Base (PGVector Test)",
                col_search["result"]["content"][0]["text"],
            )

            ret_no_site = self._mcp_post(
                token_portal,
                "tools/call",
                params={
                    "name": retriever_tool.name,
                    "arguments": {
                        "query": "NAVIS-EX merge duplicate demo records transfer historical scans",
                        "collection_id": str(collection.id),
                        "top_k": 3,
                        "top_n": 10,
                        "similarity_cutoff": 0.5,
                    },
                },
                session_id=session_id,
                req_id=21,
            ).json()
            self.assertFalse(ret_no_site["result"].get("isError"), ret_no_site)
            raw_no_site = ret_no_site["result"]["content"][0]["text"]
            try:
                payload_no_site = json.loads(raw_no_site)
            except json.JSONDecodeError:
                payload_no_site = ast.literal_eval(raw_no_site)
            self.assertGreater(payload_no_site["examined_candidates"], 0)
            self.assertGreater(payload_no_site["total_chunks"], 0)
            returned_names = {r["resource_name"] for r in payload_no_site["results"]}
            self.assertIn(art_navis.name, returned_names)
            self.assertNotIn(art_internal.name, returned_names)
            self.assertNotIn(art_draft.name, returned_names)
            self.assertNotIn(art_other_grp.name, returned_names)

            # Direct article retrieval by ID (if mh_get_knowledge_article tool is installed)
            has_get_article = bool(
                self.env["llm.tool"].sudo().search(
                    [("name", "=", "mh_get_knowledge_article"), ("active", "=", True)],
                    limit=1,
                )
            )
            if has_get_article:
                direct_ok = self._mcp_post(
                    token_portal,
                    "tools/call",
                    params={
                        "name": "mh_get_knowledge_article",
                        "arguments": {"article_id": art_navis.id},
                    },
                    session_id=session_id,
                    req_id=22,
                ).json()
                self.assertFalse(direct_ok["result"].get("isError"), direct_ok)
                self.assertIn(art_navis.name, direct_ok["result"]["content"][0]["text"])

                direct_denied = self._mcp_post(
                    token_portal,
                    "tools/call",
                    params={
                        "name": "mh_get_knowledge_article",
                        "arguments": {"article_id": art_internal.id},
                    },
                    session_id=session_id,
                    req_id=23,
                ).json()
                self.assertTrue(direct_denied["result"].get("isError"), direct_denied)

            # --- Case 2: Configured website_id = site_a ---
            self.mcp_config.sudo().write({"website_id": self.site_a.id})
            self.env.flush_all()

            ret_site_a = self._mcp_post(
                token_portal,
                "tools/call",
                params={
                    "name": retriever_tool.name,
                    "arguments": {
                        "query": "NAVIS-EX merge duplicate demo records transfer historical scans",
                        "collection_id": str(collection.id),
                        "top_k": 3,
                        "top_n": 10,
                        "similarity_cutoff": 0.5,
                    },
                },
                session_id=session_id,
                req_id=24,
            ).json()
            self.assertFalse(ret_site_a["result"].get("isError"), ret_site_a)
            raw_site_a = ret_site_a["result"]["content"][0]["text"]
            try:
                payload_site_a = json.loads(raw_site_a)
            except json.JSONDecodeError:
                payload_site_a = ast.literal_eval(raw_site_a)
            self.assertGreater(payload_site_a["examined_candidates"], 0)
            site_a_names = {r["resource_name"] for r in payload_site_a["results"]}
            self.assertIn(art_navis.name, site_a_names)
            self.assertNotIn(art_site_b.name, site_a_names)
            self.assertNotIn(art_internal.name, site_a_names)
            self.assertNotIn(art_draft.name, site_a_names)
            self.assertNotIn(art_other_grp.name, site_a_names)

            # --- Case 3: Internal direct retriever (authorized vs unauthorized) ---
            kb_user_group = self.env.ref("mh_knowledgebase.group_mh_knowledgebase_user")
            internal_kb_user = self.env["res.users"].sudo().create(
                {
                    "name": "Internal KB Reader",
                    "login": "internal_kb_reader_pgv@example.com",
                    "company_id": self.company_a.id,
                    "company_ids": [(6, 0, [self.company_a.id])],
                    "groups_id": [(6, 0, [self.internal_group.id, kb_user_group.id])],
                }
            )
            internal_res = retriever_tool.with_user(
                internal_kb_user
            ).knowledge_retriever_execute(
                query="NAVIS-EX merge duplicate demo records transfer historical scans",
                collection_id=collection.id,
                top_k=3,
                top_n=10,
                similarity_cutoff=0.5,
            )
            self.assertGreater(internal_res["examined_candidates"], 0)
            self.assertGreater(internal_res["total_chunks"], 0)
            internal_names = {r["resource_name"] for r in internal_res["results"]}
            # Internal user sees internal article and does NOT see restricted kb_group articles
            self.assertIn(art_internal.name, internal_names)
            self.assertNotIn(art_navis.name, internal_names)
            self.assertNotIn(art_other_grp.name, internal_names)

            # Internal user without KB read ACL still sees examined_candidates > 0 but 0 disclosed chunks
            unauth_internal_res = retriever_tool.with_user(
                self.mcp_admin_a
            ).knowledge_retriever_execute(
                query="NAVIS-EX merge duplicate demo records transfer historical scans",
                collection_id=collection.id,
                top_k=3,
                top_n=10,
                similarity_cutoff=0.5,
            )
            self.assertGreater(unauth_internal_res["examined_candidates"], 0)
            self.assertEqual(unauth_internal_res["total_chunks"], 0)

        self.mcp_config.sudo().write({"website_id": False})
        self.env.flush_all()
