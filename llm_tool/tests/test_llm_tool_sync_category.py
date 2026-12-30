from unittest.mock import patch

from odoo.tests import new_test_user, tagged

from .common import LLMToolCase


@tagged("post_install", "-at_install", "llm_tool")
class TestLLMToolSyncCategory(LLMToolCase):
    """Regression tests for mh-1772: raw SQL tool sync category and ORM defaults."""

    def setUp(self):
        super().setUp()
        self.internal_user = new_test_user(
            self.env,
            login="mh1772_internal_user",
            groups="base.group_user",
        )
        self.admin_user = new_test_user(
            self.env,
            login="mh1772_admin_user",
            groups="base.group_user,base.group_system,llm.group_llm_manager",
        )
        self._orig_registry = dict(type(self.LLMTool)._tool_registry)
        self._orig_xml_keys = set(type(self.LLMTool)._xml_managed_keys)
        self.addCleanup(self._restore_registry)

    def _restore_registry(self):
        type(self.LLMTool)._tool_registry = self._orig_registry
        type(self.LLMTool)._xml_managed_keys = self._orig_xml_keys

    def _make_decorated(self, name, description="Test tool", **metadata):
        def _fn(self):
            return {"ok": True}

        _fn._is_llm_tool = True
        _fn._llm_tool_name = name
        _fn._llm_tool_description = description
        _fn._llm_tool_metadata = metadata
        _fn._llm_tool_xml_managed = False
        return _fn

    def test_sync_new_decorated_tool_sets_default_general_and_visible_to_internal_user(self):
        """A newly SQL-synced function tool gets category='general' and is visible to internal users."""
        self._share_cursor_with_access_checks()
        fn = self._make_decorated("mh1772_default_cat_tool", "Default category tool")
        values = self.LLMTool._extract_tool_values("res.partner", "mh1772_default_cat", fn)
        type(self.LLMTool)._tool_registry = {
            ("res.partner", "mh1772_default_cat"): values,
        }
        type(self.LLMTool)._xml_managed_keys = set()

        result = self.LLMTool._sync_tools_to_db()
        self.assertEqual(result["created"], 1)

        tool = self.LLMTool.sudo().search([("name", "=", "mh1772_default_cat_tool")])
        self.assertEqual(len(tool), 1)
        self.assertEqual(
            tool.category,
            "general",
            "Raw SQL INSERT must persist ORM default category='general', not NULL/False",
        )

        # Verify raw DB value is not NULL
        self.env.cr.execute("SELECT category FROM llm_tool WHERE id = %s", [tool.id])
        self.assertEqual(self.env.cr.fetchone()[0], "general")

        # Internal user with general-category record rule must see the tool
        visible = self.LLMTool.with_user(self.internal_user).search([("id", "=", tool.id)])
        self.assertEqual(visible, tool)

    def test_sync_honors_explicit_technical_and_extension_category(self):
        """Explicit category='technical' and valid selection_add extension categories are persisted."""
        self._share_cursor_with_access_checks()
        fn_tech = self._make_decorated(
            "mh1772_tech_tool", "Technical tool", category="technical"
        )
        fn_invalid = self._make_decorated(
            "mh1772_invalid_cat_tool", "Invalid category tool", category="not_a_real_category"
        )
        type(self.LLMTool)._tool_registry = {
            ("res.partner", "mh1772_tech"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_tech", fn_tech
            ),
            ("res.partner", "mh1772_invalid_cat"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_invalid_cat", fn_invalid
            ),
        }
        type(self.LLMTool)._xml_managed_keys = set()

        result = self.LLMTool._sync_tools_to_db()
        self.assertEqual(result["created"], 2)

        tech_tool = self.LLMTool.sudo().search([("name", "=", "mh1772_tech_tool")])
        self.assertEqual(tech_tool.category, "technical")
        # Ordinary internal user cannot see technical tools; admin can
        self.assertFalse(
            self.LLMTool.with_user(self.internal_user).search([("id", "=", tech_tool.id)])
        )
        self.assertEqual(
            self.LLMTool.with_user(self.admin_user).search([("id", "=", tech_tool.id)]),
            tech_tool,
        )

        # Unknown category falls back safely to 'general'
        invalid_tool = self.LLMTool.sudo().search([("name", "=", "mh1772_invalid_cat_tool")])
        self.assertEqual(invalid_tool.category, "general")

        # Extension selection_add category is honored when valid on the field
        fn_ext = self._make_decorated(
            "mh1772_ext_cat_tool", "Extension category tool", category="custom_extension"
        )
        type(self.LLMTool)._tool_registry = {
            ("res.partner", "mh1772_ext_cat"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_ext_cat", fn_ext
            ),
        }
        with patch.object(
            type(self.LLMTool._fields["category"]),
            "get_values",
            return_value=["general", "technical", "custom_extension"],
        ):
            self.LLMTool._sync_tools_to_db()
        self.env.cr.execute(
            "SELECT category FROM llm_tool WHERE name = %s", ["mh1772_ext_cat_tool"]
        )
        self.assertEqual(self.env.cr.fetchone()[0], "custom_extension")

    def test_sync_repairs_null_category_for_registry_managed_records_only(self):
        """Controlled reconciliation repairs NULL categories on registry-managed auto_update tools only."""
        reg_general = self._create_test_tool(
            name="mh1772_repair_general",
            decorator_model="res.partner",
            decorator_method="mh1772_repair_general_m",
            always_include="internal",
            default=True,
        )
        reg_tech = self._create_test_tool(
            name="mh1772_repair_tech",
            decorator_model="res.partner",
            decorator_method="mh1772_repair_tech_m",
        )
        manual_locked = self._create_test_tool(
            name="mh1772_locked_null",
            decorator_model="res.partner",
            decorator_method="mh1772_locked_null_m",
            auto_update=False,
        )
        xml_tool = self._create_test_tool(
            name="mh1772_xml_null",
            decorator_model="res.partner",
            decorator_method="mh1772_xml_null_m",
        )

        # Simulate legacy NULL categories left by old raw SQL sync
        self.env.cr.execute(
            "UPDATE llm_tool SET category = NULL WHERE id IN %s",
            [tuple((reg_general | reg_tech | manual_locked | xml_tool).ids)],
        )
        self.LLMTool.invalidate_model()

        fn_gen = self._make_decorated("mh1772_repair_general", "Test tool description")
        fn_tech = self._make_decorated(
            "mh1772_repair_tech", "Test tool description", category="technical"
        )
        fn_locked = self._make_decorated("mh1772_locked_null", "Test tool description")
        type(self.LLMTool)._tool_registry = {
            ("res.partner", "mh1772_repair_general_m"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_repair_general_m", fn_gen
            ),
            ("res.partner", "mh1772_repair_tech_m"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_repair_tech_m", fn_tech
            ),
            ("res.partner", "mh1772_locked_null_m"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_locked_null_m", fn_locked
            ),
        }
        type(self.LLMTool)._xml_managed_keys = {("res.partner", "mh1772_xml_null_m")}

        result = self.LLMTool._sync_tools_to_db()
        self.assertEqual(result["updated"], 2)

        self.LLMTool.invalidate_model()
        self.assertEqual(reg_general.category, "general")
        self.assertEqual(reg_general.always_include, "internal")
        self.assertTrue(reg_general.default)
        self.assertEqual(reg_tech.category, "technical")

        # auto_update=False and xml-managed records must NOT be touched
        self.env.cr.execute(
            "SELECT id, category FROM llm_tool WHERE id IN %s",
            [tuple((manual_locked | xml_tool).ids)],
        )
        rows = dict(self.env.cr.fetchall())
        self.assertIsNone(rows[manual_locked.id])
        self.assertIsNone(rows[xml_tool.id])

    def test_sync_preserves_manual_category_override_and_is_idempotent(self):
        """Manual category changes are preserved across repeated syncs and metadata updates."""
        fn = self._make_decorated("mh1772_manual_cat", "Initial description")
        type(self.LLMTool)._tool_registry = {
            ("res.partner", "mh1772_manual_cat_m"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_manual_cat_m", fn
            ),
        }
        type(self.LLMTool)._xml_managed_keys = set()

        first = self.LLMTool._sync_tools_to_db()
        self.assertEqual(first["created"], 1)

        tool = self.LLMTool.sudo().search([("name", "=", "mh1772_manual_cat")])
        self.assertEqual(tool.category, "general")

        # Admin manually reclassifies to 'technical' while keeping auto_update=True
        tool.write({"category": "technical"})
        self.LLMTool.flush_model()

        # Repeated sync with no metadata changes is a no-op and preserves 'technical'
        second = self.LLMTool._sync_tools_to_db()
        self.assertEqual(second, {"created": 0, "updated": 0, "deactivated": 0})
        tool.invalidate_recordset()
        self.assertEqual(tool.category, "technical")

        # Metadata update (description changed) updates description but preserves manual category
        fn_updated = self._make_decorated("mh1772_manual_cat", "Updated description")
        type(self.LLMTool)._tool_registry = {
            ("res.partner", "mh1772_manual_cat_m"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_manual_cat_m", fn_updated
            ),
        }
        third = self.LLMTool._sync_tools_to_db()
        self.assertEqual(third["updated"], 1)
        tool.invalidate_recordset()
        self.assertEqual(tool.description, "Updated description")
        self.assertEqual(tool.category, "technical")

        # Fourth sync is idempotent
        fourth = self.LLMTool._sync_tools_to_db()
        self.assertEqual(fourth, {"created": 0, "updated": 0, "deactivated": 0})

    def test_sync_advisory_lock_contention_skips_cleanly(self):
        """When another worker holds the advisory lock, sync skips cleanly without duplicates."""
        fn = self._make_decorated("mh1772_lock_tool", "Lock test tool")
        type(self.LLMTool)._tool_registry = {
            ("res.partner", "mh1772_lock_m"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_lock_m", fn
            ),
        }
        type(self.LLMTool)._xml_managed_keys = set()

        # Acquire the exact same advisory lock on a second cursor to simulate a concurrent worker
        lock_key = hash(self.env.cr.dbname) & 0x7FFFFFFF
        with self.env.registry.cursor() as other_cr:
            other_cr.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_key])
            acquired = other_cr.fetchone()[0]
            self.assertTrue(acquired)

            # Current worker must skip cleanly instead of blocking or failing
            skipped = self.LLMTool._sync_tools_to_db()
            self.assertEqual(skipped, {"created": 0, "updated": 0, "deactivated": 0})

        # Once released, sync succeeds normally and creates exactly one record
        after = self.LLMTool._sync_tools_to_db()
        self.assertEqual(after["created"], 1)
        self.assertEqual(
            self.LLMTool.sudo().search_count([("name", "=", "mh1772_lock_tool")]), 1
        )

    def test_sql_insert_covers_orm_defaults_contract(self):
        """Every llm.tool stored field with an ORM default must be covered by SQL sync or explicitly exempted."""
        Model = type(self.LLMTool)
        covered = set(getattr(Model, "_SYNC_SQL_INSERT_COLUMNS", ()))
        exempted = set(getattr(Model, "_SYNC_SQL_OMITTED_DEFAULTS", ()))

        # Must cover category explicitly
        self.assertIn(
            "category",
            covered,
            "llm.tool._SYNC_SQL_INSERT_COLUMNS must include 'category'",
        )

        # Every stored field owned by llm_tool with a non-None default must be accounted for
        unaccounted = []
        for fname, field in self.LLMTool._fields.items():
            if not field.store or field.automatic or field._module != "llm_tool":
                continue
            if field.default is not None and fname not in covered and fname not in exempted:
                unaccounted.append(fname)

        self.assertFalse(
            unaccounted,
            f"llm.tool stored fields with ORM defaults missing from raw SQL sync contract: {unaccounted}. "
            "Review _sync_tools_to_db() and either populate them in SQL INSERT or document them in "
            "_SYNC_SQL_OMITTED_DEFAULTS.",
        )

        # Verify actual SQL-inserted row matches ORM defaults for core security/operational fields
        fn = self._make_decorated("mh1772_contract_tool", "Contract check tool")
        type(self.LLMTool)._tool_registry = {
            ("res.partner", "mh1772_contract_m"): self.LLMTool._extract_tool_values(
                "res.partner", "mh1772_contract_m", fn
            ),
        }
        type(self.LLMTool)._xml_managed_keys = set()
        self.LLMTool._sync_tools_to_db()

        tool = self.LLMTool.sudo().search([("name", "=", "mh1772_contract_tool")])
        self.assertEqual(tool.category, "general")
        self.assertEqual(tool.always_include, "no")
        self.assertFalse(tool.default)
        self.assertTrue(tool.active)
        self.assertTrue(tool.auto_update)
        self.assertFalse(tool.requires_user_consent)
        self.assertFalse(tool.read_only_hint)
        self.assertFalse(tool.idempotent_hint)
        self.assertTrue(tool.destructive_hint)
        self.assertTrue(tool.open_world_hint)
        if "portal_ai_safe" in tool._fields:
            self.assertFalse(tool.portal_ai_safe)
