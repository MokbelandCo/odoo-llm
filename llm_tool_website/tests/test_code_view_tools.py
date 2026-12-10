"""Tests for website-scoped QWeb view MCP tools and multi-website isolation."""

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestCodeViewTools(TransactionCase):
    """Comprehensive tests for website_search_views, website_get_view, website_save_view."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.view_tool = cls.env["website.tool.code.view"]
        cls.page_tool = cls.env["website.tool.page"]
        cls.content_tool = cls.env["website.tool.content"]
        cls.seo_tool = cls.env["website.tool.seo"]

        cls.company_a = cls.env.company
        cls.company_b = cls.env["res.company"].create({"name": "MH Test Company B"})

        # Two fixture websites in the same company
        cls.site_a = cls.env["website"].create(
            {
                "name": "Fixture Site A",
                "domain": "http://site-a.local",
                "company_id": cls.company_a.id,
            }
        )
        cls.site_b = cls.env["website"].create(
            {
                "name": "Fixture Site B",
                "domain": "http://site-b.local",
                "company_id": cls.company_a.id,
            }
        )
        # Third fixture website in a different company
        cls.site_c = cls.env["website"].create(
            {
                "name": "Fixture Site C (Other Co)",
                "domain": "http://site-c.local",
                "company_id": cls.company_b.id,
            }
        )

        # Ensure admin has access to both companies for setup/assertions
        cls.env.user.company_ids = [(4, cls.company_b.id)]

        # Create a shared keyed header-like view (website_id=False)
        cls.shared_header = cls.env["ir.ui.view"].create(
            {
                "name": "Fixture Shared Header Text",
                "key": "website.mh_test_shared_header_text",
                "type": "qweb",
                "mode": "primary",
                "website_id": False,
                "arch_db": (
                    '<t t-name="website.mh_test_shared_header_text">'
                    '<span class="mh_header_banner">Default Shared Header</span>'
                    "</t>"
                ),
            }
        )

        # Create a shared keyless extension view (website_id=False, key=NULL in DB)
        cls.shared_keyless = cls.env["ir.ui.view"].create(
            {
                "name": "Fixture Shared Keyless View",
                "key": False,
                "type": "qweb",
                "mode": "extension",
                "inherit_id": cls.shared_header.id,
                "website_id": False,
                "arch_db": (
                    '<xpath expr="//span[@class=\'mh_header_banner\']" position="inside">'
                    "<i></i>"
                    "</xpath>"
                ),
            }
        )
        cls.env.cr.execute(
            "UPDATE ir_ui_view SET key = '' WHERE id = %s",
            (cls.shared_keyless.id,),
        )
        cls.shared_keyless.invalidate_recordset()

        # Create an inactive shared view
        cls.shared_inactive = cls.env["ir.ui.view"].create(
            {
                "name": "Fixture Inactive Shared View",
                "key": "website.mh_test_inactive_shared",
                "type": "qweb",
                "mode": "primary",
                "active": False,
                "website_id": False,
                "arch_db": (
                    '<t t-name="website.mh_test_inactive_shared">'
                    "<div>Inactive Content</div>"
                    "</t>"
                ),
            }
        )

        # Create site-specific homepage-like page for A and B
        res_a = cls.site_a.with_context(website_id=cls.site_a.id).new_page(
            name="Site A Landing", add_menu=True
        )
        cls.page_a = cls.env["website.page"].browse(res_a["page_id"])
        res_b = cls.site_b.with_context(website_id=cls.site_b.id).new_page(
            name="Site B Landing", add_menu=True
        )
        cls.page_b = cls.env["website.page"].browse(res_b["page_id"])

        # Users for permission & company tests
        designer_group = cls.env.ref("website.group_website_designer")
        internal_group = cls.env.ref("base.group_user")

        cls.designer_co_a = cls.env["res.users"].create(
            {
                "name": "Designer Company A",
                "login": "mh_designer_co_a",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "group_ids": [(6, 0, [internal_group.id, designer_group.id])],
            }
        )
        cls.non_designer = cls.env["res.users"].create(
            {
                "name": "Non Designer Internal",
                "login": "mh_non_designer",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "group_ids": [(6, 0, [internal_group.id])],
            }
        )

    # ------------------------------------------------------------------
    # Explicit website_id & Authorization guards
    # ------------------------------------------------------------------

    def test_invalid_or_missing_website_id_rejected(self):
        for bad_id in (None, 0, -1, True, False, "1", 9999999):
            with self.assertRaises(UserError):
                self.view_tool.website_search_views(website_id=bad_id)

    def test_unauthorized_user_rejected(self):
        tool_unauth = self.view_tool.with_user(self.non_designer)
        with self.assertRaises(AccessError):
            tool_unauth.website_search_views(website_id=self.site_a.id)
        with self.assertRaises(AccessError):
            tool_unauth.website_get_view(
                website_id=self.site_a.id, key=self.shared_header.key
            )
        with self.assertRaises(AccessError):
            tool_unauth.website_save_view(
                website_id=self.site_a.id,
                operation="create",
                key="website.mh_unauth_tpl",
                name="Unauth",
                arch='<t t-name="website.mh_unauth_tpl"><div/></t>',
                confirm=False,
            )

    def test_different_company_rejected_for_single_company_designer(self):
        tool_co_a = self.view_tool.with_user(self.designer_co_a)
        # Allowed on Site A (company A)
        res = tool_co_a.website_search_views(
            website_id=self.site_a.id, query="mh_test_shared_header_text"
        )
        self.assertGreaterEqual(res["count"], 1)
        # Rejected on Site C (company B)
        with self.assertRaises(AccessError):
            tool_co_a.website_search_views(website_id=self.site_c.id)

    # ------------------------------------------------------------------
    # Search & Get isolation
    # ------------------------------------------------------------------

    def test_search_views_strict_site_isolation(self):
        res_a = self.view_tool.website_search_views(
            website_id=self.site_a.id,
            query="Landing",
            include_shared=False,
        )
        ids_a = {v["id"] for v in res_a["views"]}
        self.assertIn(self.page_a.view_id.id, ids_a)
        self.assertNotIn(self.page_b.view_id.id, ids_a)
        for v in res_a["views"]:
            self.assertEqual(v["website_id"], self.site_a.id)

        # Page URL filter
        res_url = self.view_tool.website_search_views(
            website_id=self.site_a.id,
            page_url=self.page_a.url,
        )
        self.assertIn(self.page_a.view_id.id, {v["id"] for v in res_url["views"]})
        self.assertNotIn(self.page_b.view_id.id, {v["id"] for v in res_url["views"]})

        # Inactive filter
        res_active = self.view_tool.website_search_views(
            website_id=self.site_a.id,
            query="mh_test_inactive_shared",
            include_inactive=False,
        )
        self.assertEqual(res_active["count"], 0)
        res_inact = self.view_tool.website_search_views(
            website_id=self.site_a.id,
            query="mh_test_inactive_shared",
            include_inactive=True,
        )
        self.assertEqual(res_inact["count"], 1)
        self.assertFalse(res_inact["views"][0]["active"])

    def test_cross_site_view_id_rejected(self):
        with self.assertRaises(AccessError):
            self.view_tool.website_get_view(
                website_id=self.site_a.id, view_id=self.page_b.view_id.id
            )
        with self.assertRaises(AccessError):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="update",
                view_id=self.page_b.view_id.id,
                arch='<t><div/></t>',
                confirm=False,
            )

    # ------------------------------------------------------------------
    # Shared header COW, repeat reuse, preview/confirm, stale revision
    # ------------------------------------------------------------------

    def test_shared_header_cow_and_repeat_update_reuses_override(self):
        # 1. Read shared header on site A
        info_a = self.view_tool.website_get_view(
            website_id=self.site_a.id, key=self.shared_header.key
        )
        self.assertEqual(info_a["ownership"], "shared")
        self.assertTrue(info_a["is_effective"])
        self.assertIn("Default Shared Header", info_a["arch"])

        new_arch_v1 = (
            '<t t-name="website.mh_test_shared_header_text">'
            '<span class="mh_header_banner">Site A Custom Header v1</span>'
            "</t>"
        )

        # 2. Preview produces no DB changes
        preview = self.view_tool.website_save_view(
            website_id=self.site_a.id,
            operation="update",
            key=self.shared_header.key,
            arch=new_arch_v1,
            confirm=False,
        )
        self.assertEqual(preview["status"], "preview")
        self.assertFalse(preview["persisted"])
        self.assertTrue(preview["cow_triggered"])
        self.assertIn("Site A Custom Header v1", preview["diff"])
        self.assertEqual(
            self.env["ir.ui.view"].search_count(
                [("key", "=", self.shared_header.key), ("website_id", "=", self.site_a.id)]
            ),
            0,
        )

        # 3. Confirm without expected_revision rejected
        with self.assertRaises(UserError):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="update",
                key=self.shared_header.key,
                arch=new_arch_v1,
                confirm=True,
            )

        # 4. Confirm with stale revision rejected
        with self.assertRaises(UserError):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="update",
                key=self.shared_header.key,
                arch=new_arch_v1,
                expected_revision="rev_0000000000000000",
                confirm=True,
            )

        # 5. Confirm with matching expected_revision creates COW override for Site A
        applied_v1 = self.view_tool.website_save_view(
            website_id=self.site_a.id,
            operation="update",
            key=self.shared_header.key,
            arch=new_arch_v1,
            expected_revision=preview["expected_revision"],
            confirm=True,
        )
        self.assertEqual(applied_v1["status"], "applied")
        self.assertTrue(applied_v1["persisted"])
        self.assertTrue(applied_v1["cow_triggered"])
        override_id = applied_v1["effective_view_id"]
        self.assertNotEqual(override_id, self.shared_header.id)

        # Verify rendered QWeb on Site A vs Site B & shared original unchanged
        rendered_a = self.env["ir.qweb"].with_context(
            website_id=self.site_a.id
        )._render(self.shared_header.key)
        rendered_b = self.env["ir.qweb"].with_context(
            website_id=self.site_b.id
        )._render(self.shared_header.key)
        self.assertIn("Site A Custom Header v1", str(rendered_a))
        self.assertIn("Default Shared Header", str(rendered_b))
        self.assertNotIn("Site A Custom Header v1", str(rendered_b))
        self.shared_header.invalidate_recordset()
        self.assertIn("Default Shared Header", self.shared_header.arch_db)

        # 6. Concurrent/stale revision using old token must fail
        with self.assertRaises(UserError):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="update",
                key=self.shared_header.key,
                arch=new_arch_v1,
                expected_revision=preview["expected_revision"],
                confirm=True,
            )

        # 7. Repeat update on Site A reuses existing override (no duplicate created)
        new_arch_v2 = (
            '<t t-name="website.mh_test_shared_header_text">'
            '<span class="mh_header_banner">Site A Custom Header v2</span>'
            "</t>"
        )
        applied_v2 = self.view_tool.website_save_view(
            website_id=self.site_a.id,
            operation="update",
            view_id=self.shared_header.id,  # even when passing shared ID
            arch=new_arch_v2,
            expected_revision=applied_v1["revision"],
            confirm=True,
        )
        self.assertEqual(applied_v2["effective_view_id"], override_id)
        self.assertTrue(applied_v2["reused_override"])
        self.assertEqual(
            self.env["ir.ui.view"].search_count(
                [("key", "=", self.shared_header.key), ("website_id", "=", self.site_a.id)]
            ),
            1,
        )

        # Verify persisted audit records exist for preview and applied
        # (rejected calls inside assertRaises roll back their inner savepoint in TransactionCase)
        audits = self.env["website.tool.code.audit"].search(
            [
                ("website_id", "=", self.site_a.id),
                ("target_ref", "=", self.shared_header.key),
            ]
        )
        statuses = set(audits.mapped("status"))
        self.assertTrue({"preview", "applied"}.issubset(statuses))

    def test_keyless_shared_view_rejected_without_global_key_mutation(self):
        self.assertFalse(self.shared_keyless.key)
        with self.assertRaises(UserError):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="update",
                view_id=self.shared_keyless.id,
                arch="<t><div>Attempted edit</div></t>",
                confirm=False,
            )
        self.shared_keyless.invalidate_recordset()
        self.assertFalse(self.shared_keyless.key)
        self.assertIn("<i/>", self.shared_keyless.arch_db)

    # ------------------------------------------------------------------
    # Create standalone & inherited views
    # ------------------------------------------------------------------

    def test_create_standalone_and_inherited_view_isolated_to_site_a(self):
        # Standalone template for Site A
        standalone_arch = (
            '<t t-name="website.mh_site_a_standalone">'
            '<div class="mh-a-only">Site A Widget</div>'
            "</t>"
        )
        created = self.view_tool.website_save_view(
            website_id=self.site_a.id,
            operation="create",
            key="website.mh_site_a_standalone",
            name="Site A Standalone Widget",
            arch=standalone_arch,
            confirm=True,
        )
        self.assertTrue(created["persisted"])
        view_rec = self.env["ir.ui.view"].browse(created["effective_view_id"])
        self.assertEqual(view_rec.website_id.id, self.site_a.id)

        # Duplicate key rejected
        with self.assertRaises(UserError):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="create",
                key="website.mh_site_a_standalone",
                name="Duplicate",
                arch=standalone_arch,
                confirm=True,
            )

        # Inherited view without explicit mode rejected
        inh_arch = (
            '<xpath expr="//span[@class=\'mh_header_banner\']" position="after">'
            '<span class="mh_extra_badge">Site A Badge</span>'
            "</xpath>"
        )
        with self.assertRaises(UserError):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="create",
                key="website.mh_site_a_header_ext",
                name="Site A Header Ext",
                inherit_key=self.shared_header.key,
                arch=inh_arch,
                confirm=True,
            )

        # Inherited view with foreign parent ID rejected
        with self.assertRaises(AccessError):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="create",
                key="website.mh_cross_site_parent_ext",
                name="Cross Site Parent",
                inherit_key=str(self.page_b.view_id.id),
                mode="extension",
                arch='<xpath expr="//div" position="inside"><span/></xpath>',
                confirm=True,
            )

        # Inherited view with explicit mode='extension' succeeds on Site A only
        inh_res = self.view_tool.website_save_view(
            website_id=self.site_a.id,
            operation="create",
            key="website.mh_site_a_header_ext",
            name="Site A Header Ext",
            inherit_key=self.shared_header.key,
            mode="extension",
            arch=inh_arch,
            confirm=True,
        )
        self.assertTrue(inh_res["persisted"])
        rendered_a = self.env["ir.qweb"].with_context(
            website_id=self.site_a.id
        )._render(self.shared_header.key)
        rendered_b = self.env["ir.qweb"].with_context(
            website_id=self.site_b.id
        )._render(self.shared_header.key)
        self.assertIn("Site A Badge", str(rendered_a))
        self.assertNotIn("Site A Badge", str(rendered_b))

    # ------------------------------------------------------------------
    # QWeb security & malformed XML/XPath rollback
    # ------------------------------------------------------------------

    def test_unsafe_qweb_expressions_rejected(self):
        unsafe_snippets = [
            '<t t-name="website.mh_bad1"><span t-out="request.env[\'ir.config_parameter\'].sudo().get_param(\'database.secret\')"/></t>',
            '<t t-name="website.mh_bad2"><span t-esc="\'\'.__class__.__mro__[1].__subclasses__()"/></t>',
            '<t t-name="website.mh_bad3"><span t-out="eval(\'1+1\')"/></t>',
            '<t t-name="website.mh_bad4"><?python import os ?><div>x</div></t>',
            '<t t-name="website.mh_bad5"><div t-debug="pdb"/></t>',
            '<t t-name="website.mh_bad6"><div t-attf-class="#{user.with_user(1).name}"/></t>',
        ]
        for idx, bad_arch in enumerate(unsafe_snippets):
            with self.assertRaises(UserError, msg=f"Snippet {idx} should be rejected"):
                self.view_tool.website_save_view(
                    website_id=self.site_a.id,
                    operation="create",
                    key=f"website.mh_bad_qweb_{idx}",
                    name=f"Bad QWeb {idx}",
                    arch=bad_arch,
                    confirm=True,
                )

    def test_malformed_xml_and_xpath_rejected_with_rollback(self):
        with self.assertRaises(UserError):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="create",
                key="website.mh_bad_xml",
                name="Bad XML",
                arch="<t><div>unclosed</t>",
                confirm=True,
            )
        self.assertEqual(
            self.env["ir.ui.view"].search_count([("key", "=", "website.mh_bad_xml")]),
            0,
        )

        # Invalid XPath target that does not exist in parent
        with self.assertRaises(Exception):
            self.view_tool.website_save_view(
                website_id=self.site_a.id,
                operation="create",
                key="website.mh_bad_xpath",
                name="Bad XPath",
                inherit_key=self.shared_header.key,
                mode="extension",
                arch='<xpath expr="//nonexistent_tag_xyz" position="after"><span/></xpath>',
                confirm=True,
            )
        self.assertEqual(
            self.env["ir.ui.view"].search_count([("key", "=", "website.mh_bad_xpath")]),
            0,
        )

    # ------------------------------------------------------------------
    # Existing page/content/SEO COW hardening regression
    # ------------------------------------------------------------------

    def test_shared_page_tools_use_cow_and_preserve_global_and_menus(self):
        shared_view = self.env["ir.ui.view"].create(
            {
                "name": "Shared Page View",
                "key": "website.mh_shared_page_test",
                "type": "qweb",
                "website_id": False,
                "arch_db": (
                    '<t t-name="website.mh_shared_page_test">'
                    '<t t-call="website.layout">'
                    '<div id="wrap"><p>Global Page Body</p></div>'
                    "</t></t>"
                ),
            }
        )
        shared_page = self.env["website.page"].create(
            {
                "name": "Shared Info Page",
                "url": "/mh-shared-info",
                "view_id": shared_view.id,
                "website_id": False,
                "is_published": True,
            }
        )
        menu_a = self.env["website.menu"].create(
            {
                "name": "Shared Info Menu A",
                "url": "/mh-shared-info",
                "page_id": shared_page.id,
                "website_id": self.site_a.id,
            }
        )

        # Update content on Site A -> must COW, leave shared original untouched, rebind Site A menu
        self.content_tool.website_update_page_content(
            page="/mh-shared-info",
            content=(
                '<t t-name="website.mh_shared_page_test">'
                '<t t-call="website.layout">'
                '<div id="wrap"><p>Site A Only Body</p></div>'
                "</t></t>"
            ),
            website=str(self.site_a.id),
        )
        shared_view.invalidate_recordset()
        self.assertIn("Global Page Body", shared_view.arch_db)

        content_a = self.content_tool.website_get_page_content(
            page="/mh-shared-info", website=str(self.site_a.id)
        )
        content_b = self.content_tool.website_get_page_content(
            page="/mh-shared-info", website=str(self.site_b.id)
        )
        self.assertIn("Site A Only Body", content_a["content"])
        self.assertIn("Global Page Body", content_b["content"])

        menu_a.invalidate_recordset()
        self.assertEqual(menu_a.page_id.website_id.id, self.site_a.id)
        self.assertTrue(menu_a.page_id.is_published)

        # SEO update on Site B must not touch Site A or global
        self.seo_tool.website_update_seo(
            page="/mh-shared-info",
            meta_title="Site B Meta Title",
            website=str(self.site_b.id),
        )
        seo_a = self.seo_tool.website_get_seo(
            page="/mh-shared-info", website=str(self.site_a.id)
        )
        seo_b = self.seo_tool.website_get_seo(
            page="/mh-shared-info", website=str(self.site_b.id)
        )
        self.assertEqual(seo_b["meta_title"], "Site B Meta Title")
        self.assertNotEqual(seo_a["meta_title"], "Site B Meta Title")
