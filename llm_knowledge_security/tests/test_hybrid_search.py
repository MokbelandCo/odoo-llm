"""Red-to-green regression tests for MH-1869 shared keyword, semantic, and hybrid retrieval."""

from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, tagged


@tagged("llm_knowledge_security", "post_install", "-at_install", "mh_1869")
class TestKnowledgeHybridSearch(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.internal_group = cls.env.ref("base.group_user")
        cls.portal_group = cls.env.ref("base.group_portal")
        cls.company = cls.env.company

        cls.internal_user = cls.env["res.users"].create(
            {
                "name": "Hybrid Internal User",
                "login": "hybrid-internal@example.com",
                "company_id": cls.company.id,
                "company_ids": [(6, 0, [cls.company.id])],
                "group_ids": [(6, 0, cls.internal_group.ids)],
            }
        )
        cls.portal_user = cls.env["res.users"].create(
            {
                "name": "Hybrid Portal User",
                "login": "hybrid-portal@example.com",
                "company_id": cls.company.id,
                "company_ids": [(6, 0, [cls.company.id])],
                "group_ids": [(6, 0, cls.portal_group.ids)],
            }
        )

        provider_services = cls.env["llm.provider"]._get_available_services()
        if provider_services:
            cls.provider = cls.env["llm.provider"].create(
                {"name": "Hybrid Provider", "service": provider_services[0][0]}
            )
        else:
            with patch.object(
                type(cls.env["llm.provider"]),
                "_get_available_services",
                return_value=[("test_dummy", "Test Dummy")],
            ):
                cls.provider = cls.env["llm.provider"].create(
                    {"name": "Hybrid Provider", "service": "test_dummy"}
                )

        cls.embedding_model = cls.env["llm.model"].create(
            {
                "name": "Hybrid Embedding Model",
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
                {"name": "Hybrid PGVector Store", "service": pgvector_service}
            )
        else:
            with patch.object(
                type(cls.env["llm.store"]),
                "_get_available_services",
                return_value=[("test_dummy", "Test Dummy")],
            ):
                cls.store = cls.env["llm.store"].create(
                    {"name": "Hybrid Dummy Store", "service": "test_dummy"}
                )

        cls.retriever = cls.env["llm.tool"].search(
            [("implementation", "=", "knowledge_retriever")], limit=1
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

    def _create_resource(self, source, collections, **kwargs):
        vals = {
            "name": source.display_name,
            "model_id": self.env["ir.model"]._get_id(source._name),
            "res_id": source.id,
            "collection_ids": [(6, 0, collections.ids)],
            "content": kwargs.pop("content", f"Content for {source.display_name}"),
        }
        vals.update(kwargs)
        return self.env["llm.resource"].create(vals)

    def _create_chunk(self, resource, content, sequence=10):
        return self.env["llm.knowledge.chunk"].create(
            {
                "resource_id": resource.id,
                "sequence": sequence,
                "content": content,
            }
        )

    def test_generic_retriever_lexical_only_and_domain_without_embedding_call(self):
        """MH-1869 red->green: knowledge_retriever lexical-only + optional domain, zero embedding calls."""
        if not self.retriever:
            self.skipTest("llm_tool_knowledge not installed")

        col = self._create_collection("Generic Lexical Collection")
        p_navis = self.env["res.partner"].create({"name": "NAVIS-EX Scanner Guide"})
        p_other = self.env["res.partner"].create({"name": "Other Scanner Guide"})

        res_navis = self._create_resource(p_navis, col, content="NAVIS-EX setup manual")
        res_other = self._create_resource(p_other, col, content="NAVIS-EX mention in body")
        c_navis = self._create_chunk(res_navis, "NAVIS-EX setup manual and calibration")
        c_other = self._create_chunk(res_other, "References NAVIS-EX in appendix")

        with patch.object(
            type(self.embedding_model),
            "embedding",
            side_effect=AssertionError("Lexical-only retrieval must not call embedding()"),
        ), patch.object(
            type(col),
            "search_vectors",
            side_effect=AssertionError("Lexical-only retrieval must not call search_vectors()"),
        ):
            res = self.retriever.with_user(
                self.internal_user
            ).knowledge_retriever_execute(
                collection_id=col.id,
                keywords=["NAVIS-EX"],
                top_n=5,
                top_k=2,
            )

        self.assertEqual(res["search_mode"], "keyword")
        self.assertEqual(res["total_chunks"], 2)
        # Title match ranked before body-only match
        self.assertEqual(res["results"][0]["chunk_id"], c_navis.id)
        self.assertEqual(res["results"][0]["match_type"], "keyword")
        self.assertIn("NAVIS-EX", res["results"][0]["matched_keywords"])
        self.assertIsNone(res["results"][0]["similarity"])
        self.assertNotIn("similarity_percentage", res["results"][0])

        # Validated domain restricts lexical result
        with patch.object(
            type(self.embedding_model),
            "embedding",
            side_effect=AssertionError("Lexical-only retrieval must not call embedding()"),
        ):
            narrowed = self.retriever.with_user(
                self.internal_user
            ).knowledge_retriever_execute(
                collection_id=col.id,
                keywords=["NAVIS-EX"],
                domain=[["resource_id", "=", res_other.id]],
                top_n=5,
            )
        self.assertEqual(narrowed["total_chunks"], 1)
        self.assertEqual(narrowed["results"][0]["chunk_id"], c_other.id)

        # Invalid/malicious domain rejected clearly
        with self.assertRaises(ValidationError):
            self.retriever.with_user(self.internal_user).knowledge_retriever_execute(
                collection_id=col.id,
                keywords=["NAVIS-EX"],
                domain=[["resource_id.owner_id.password", "ilike", "x"]],
            )

        # Empty query + empty keywords + no domain rejected (never unbounded dump)
        with self.assertRaises(UserError):
            self.retriever.with_user(self.internal_user).knowledge_retriever_execute(
                collection_id=col.id,
                query="   ",
                keywords=["", "  "],
            )

    def test_generic_retriever_hybrid_dedup_and_source_without_chunks(self):
        """Hybrid merges lexical + semantic, deduplicates collisions, supports source without chunks."""
        if not self.retriever:
            self.skipTest("llm_tool_knowledge not installed")

        col = self._create_collection("Generic Hybrid Collection")
        p_exact = self.env["res.partner"].create({"name": "NAVIS-EX Exact Partner"})
        p_sem = self.env["res.partner"].create({"name": "Conceptual Imaging Guide"})
        p_no_chunks = self.env["res.partner"].create({"name": "NAVIS-EX Unchunked Doc"})

        res_exact = self._create_resource(p_exact, col, content="NAVIS-EX exact doc")
        res_sem = self._create_resource(p_sem, col, content="Consolidate historical scans")
        res_no_chunks = self._create_resource(
            p_no_chunks, col, content="NAVIS-EX troubleshooting without chunks"
        )

        c_exact = self._create_chunk(res_exact, "NAVIS-EX exact doc")
        c_sem = self._create_chunk(res_sem, "Consolidate historical scans")

        def fake_search_vectors(self_col, query_vector, limit=10, filter=None, **kwargs):
            min_sim = kwargs.get("min_similarity", 0.5)
            offset = kwargs.get("offset", 0)
            items = [
                {"id": c_sem.id, "score": 0.88},
                {"id": c_exact.id, "score": 0.62},
            ]
            filtered = [i for i in items if i["score"] >= min_sim]
            return filtered[offset : offset + limit]

        with patch.object(
            type(col), "search_vectors", autospec=True, side_effect=fake_search_vectors
        ), patch.object(
            type(self.embedding_model), "embedding", return_value=[[0.1, 0.2]]
        ):
            res = self.retriever.with_user(
                self.internal_user
            ).knowledge_retriever_execute(
                collection_id=col.id,
                query="consolidate historical scans",
                keywords=["NAVIS-EX"],
                top_n=3,
                top_k=1,
                similarity_cutoff=0.5,
            )

        self.assertEqual(res["search_mode"], "hybrid")
        resource_ids = [row["resource_id"] for row in res["results"]]
        # Collision on res_exact must not consume top_n twice -> all 3 resources returned!
        self.assertEqual(len(resource_ids), 3)
        self.assertEqual(set(resource_ids), {res_exact.id, res_sem.id, res_no_chunks.id})

        by_res = {row["resource_id"]: row for row in res["results"]}
        self.assertEqual(by_res[res_exact.id]["match_type"], "both")
        self.assertEqual(by_res[res_sem.id]["match_type"], "semantic")
        self.assertEqual(by_res[res_no_chunks.id]["match_type"], "keyword")
        self.assertFalse(by_res[res_no_chunks.id]["chunk_id"])

    def test_project_task_source_extension_and_portal_isolation(self):
        """Demonstrate independent source adapter (project.task) with domain schema + ACLs."""
        if not self.retriever or "project.task" not in self.env:
            self.skipTest("project.task or llm_tool_knowledge not installed")

        proj_a = self.env["project.project"].create(
            {"name": "Project Alpha", "privacy_visibility": "employees"}
        )
        proj_b = self.env["project.project"].create(
            {"name": "Project Beta", "privacy_visibility": "employees"}
        )
        t_a = self.env["project.task"].create(
            {"name": "NAVIS-EX Firmware Upgrade", "project_id": proj_a.id}
        )
        t_b = self.env["project.task"].create(
            {"name": "NAVIS-EX Driver Patch", "project_id": proj_b.id}
        )
        col = self._create_collection("Project Tasks Collection")
        r_a = self._create_resource(t_a, col, content="Upgrade NAVIS-EX firmware")
        r_b = self._create_resource(t_b, col, content="Patch NAVIS-EX driver")
        self._create_chunk(r_a, "Upgrade NAVIS-EX firmware")
        self._create_chunk(r_b, "Patch NAVIS-EX driver")

        # Internal user filters by project_id via project.task's source adapter domain schema
        with patch.object(
            type(self.embedding_model),
            "embedding",
            side_effect=AssertionError("Keyword-only must not call embedding()"),
        ):
            res = self.retriever.with_user(
                self.internal_user
            ).knowledge_retriever_execute(
                collection_id=col.id,
                keywords=["NAVIS-EX"],
                domain=[["project_id", "=", proj_a.id]],
                top_n=5,
            )
        self.assertEqual(res["total_chunks"], 1)
        self.assertEqual(res["results"][0]["source_res_id"], t_a.id)

        # Portal user cannot access internal project tasks via keyword or domain search
        with self.assertRaises(AccessError):
            self.retriever.with_user(self.portal_user).knowledge_retriever_execute(
                collection_id=col.id,
                keywords=["NAVIS-EX"],
            )

    def test_pgvector_real_semantic_and_hybrid_ranking(self):
        """Real PGVector-backed semantic + hybrid ranking test."""
        if not self.retriever or self.store.service != "pgvector":
            self.skipTest("pgvector store not available")

        col = self._create_collection("Real PGVector Hybrid Collection")
        p_exact = self.env["res.partner"].create({"name": "NAVIS-EX Exact PGVector"})
        p_sem = self.env["res.partner"].create({"name": "Semantic Only PGVector"})
        r_exact = self._create_resource(p_exact, col, content="NAVIS-EX exact token")
        r_sem = self._create_resource(p_sem, col, content="Consolidating patient scans")
        c_exact = self._create_chunk(r_exact, "NAVIS-EX exact token")
        c_sem = self._create_chunk(r_sem, "Consolidating patient scans")

        # Insert real 4-dim vectors: query=[1, 0, 0, 0]
        # c_sem has cosine sim ~0.99; c_exact has cosine sim ~0.30 (< 0.5 cutoff!)
        col.insert_vectors(
            vectors=[
                [0.3, 0.9539, 0.0, 0.0],
                [0.99, 0.141, 0.0, 0.0],
            ],
            metadata=[
                {"resource_id": r_exact.id, "chunk_id": c_exact.id},
                {"resource_id": r_sem.id, "chunk_id": c_sem.id},
            ],
            ids=[c_exact.id, c_sem.id],
        )

        with patch.object(
            type(self.embedding_model), "embedding", return_value=[[1.0, 0.0, 0.0, 0.0]]
        ):
            # Semantic-only at cutoff 0.5 returns ONLY c_sem
            sem_only = self.retriever.with_user(
                self.internal_user
            ).knowledge_retriever_execute(
                collection_id=col.id,
                query="consolidating patient scans",
                similarity_cutoff=0.5,
                top_n=5,
            )
            self.assertEqual([r["chunk_id"] for r in sem_only["results"]], [c_sem.id])

            # Hybrid retains c_exact despite 0.30 < 0.5 AND includes c_sem from real pgvector!
            hybrid = self.retriever.with_user(
                self.internal_user
            ).knowledge_retriever_execute(
                collection_id=col.id,
                query="consolidating patient scans",
                keywords=["NAVIS-EX"],
                similarity_cutoff=0.5,
                top_n=5,
            )
            self.assertEqual(hybrid["search_mode"], "hybrid")
            chunk_ids = [r["chunk_id"] for r in hybrid["results"]]
            self.assertEqual(chunk_ids, [c_exact.id, c_sem.id])
