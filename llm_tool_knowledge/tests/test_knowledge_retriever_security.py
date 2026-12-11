from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "llm_tool_knowledge", "mh_1779")
class TestKnowledgeRetrieverSecurity(TransactionCase):
    """Verify dynamic get_input_schema and execute respect user ACLs and record rules."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tool = cls.env.ref("llm_tool_knowledge.llm_tool_knowledge_retriever")
        cls.Collection = cls.env["llm.knowledge.collection"]

        cls.internal_user = cls.env["res.users"].create(
            {
                "name": "KB Retriever Internal",
                "login": "kb_ret_internal",
                "email": "kb_ret_internal@example.com",
                "groups_id": [(6, 0, [cls.env.ref("base.group_user").id])],
            }
        )
        cls.portal_user = cls.env["res.users"].create(
            {
                "name": "KB Retriever Portal",
                "login": "kb_ret_portal",
                "email": "kb_ret_portal@example.com",
                "groups_id": [(6, 0, [cls.env.ref("base.group_portal").id])],
            }
        )
        cls.public_user = cls.env.ref("base.public_user")

        # Create minimal store + embedding model fixtures without requiring an external vector DB.
        cls.env.cr.execute(
            "INSERT INTO llm_provider (name, service, active, company_id) "
            "VALUES ('Test KB Provider', 'test_kb', true, %s) RETURNING id",
            [cls.env.company.id],
        )
        provider_id = cls.env.cr.fetchone()[0]
        cls.env.cr.execute(
            "INSERT INTO llm_model (name, provider_id, model_use, active) "
            "VALUES ('test-embed', %s, 'embedding', true) RETURNING id",
            [provider_id],
        )
        embed_model_id = cls.env.cr.fetchone()[0]
        cls.env.cr.execute(
            "INSERT INTO llm_store (name, service, active) "
            "VALUES ('Test KB Store', 'test_kb', true) RETURNING id"
        )
        store_id = cls.env.cr.fetchone()[0]

        with patch.object(
            type(cls.Collection), "_initialize_store", return_value=True
        ):
            cls.visible_collection = cls.Collection.create(
                {
                    "name": "Public Support KB",
                    "active": True,
                    "store_id": store_id,
                    "embedding_model_id": embed_model_id,
                }
            )
            cls.secret_collection = cls.Collection.create(
                {
                    "name": "Confidential Staff Runbook",
                    "active": True,
                    "store_id": store_id,
                    "embedding_model_id": embed_model_id,
                }
            )

    def test_01_local_knowledge_retriever_not_flagged_portal_safe(self):
        if "portal_ai_safe" in self.tool._fields:
            self.assertFalse(self.tool.portal_ai_safe)

    def test_02_get_input_schema_respects_acls_and_record_rules(self):
        # Portal and public users have no read ACL on llm.tool or llm.knowledge.collection:
        # direct get_input_schema raises AccessError and _get_available_collections returns [].
        for external_user in (self.portal_user, self.public_user):
            with self.assertRaises(AccessError):
                self.tool.with_user(external_user).get_input_schema()
            self.assertEqual(
                self.env["llm.tool"].with_user(external_user)._get_available_collections(),
                [],
            )

        # Internal user with a record rule hiding secret_collection sees only visible_collection.
        rule = self.env["ir.rule"].sudo().create(
            {
                "name": "Test: hide confidential collection",
                "model_id": self.env.ref(
                    "llm_knowledge.model_llm_knowledge_collection"
                ).id,
                "global": True,
                "domain_force": f"[('id', '!=', {self.secret_collection.id})]",
            }
        )
        try:
            schema = self.tool.with_user(self.internal_user).get_input_schema()
            desc = schema["properties"]["collection_id"].get("description", "")
            self.assertIn("Public Support KB", desc)
            self.assertNotIn("Confidential Staff Runbook", desc)
            self.assertNotIn(f"(ID: {self.secret_collection.id})", desc)
        finally:
            rule.unlink()

    def test_03_execute_rejects_stale_and_forbidden_collection_ids(self):
        # Stale / nonexistent collection ID -> ValueError.
        with self.assertRaisesRegex(ValueError, "Collection not found"):
            self.tool.with_user(self.internal_user).knowledge_retriever_execute(
                query="test", collection_id=999999999
            )

        # Portal user without read ACL on llm.knowledge.collection -> AccessError.
        with self.assertRaises(AccessError):
            self.tool.with_user(self.portal_user).knowledge_retriever_execute(
                query="test", collection_id=self.visible_collection.id
            )

        # Internal user blocked by record rule -> AccessError.
        rule = self.env["ir.rule"].sudo().create(
            {
                "name": "Test: block secret collection read",
                "model_id": self.env.ref(
                    "llm_knowledge.model_llm_knowledge_collection"
                ).id,
                "global": True,
                "domain_force": f"[('id', '!=', {self.secret_collection.id})]",
            }
        )
        try:
            with self.assertRaises(AccessError):
                self.tool.with_user(self.internal_user).knowledge_retriever_execute(
                    query="test", collection_id=self.secret_collection.id
                )
        finally:
            rule.unlink()
