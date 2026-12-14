"""Tests for website-scoped JS/SCSS/CSS asset MCP tools and multi-website isolation."""

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestCodeAssetTools(TransactionCase):
    """Comprehensive tests for website_search_assets, website_get_asset, website_save_asset."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.asset_tool = cls.env["website.tool.code.asset"]
        cls.media_tool = cls.env["website.tool.media"]
        cls.redirect_tool = cls.env["website.tool.redirect"]

        cls.company_a = cls.env.company
        cls.company_b = cls.env["res.company"].create({"name": "MH Asset Co B"})
        cls.env.user.company_ids = [(4, cls.company_b.id)]

        cls.site_a = cls.env["website"].create(
            {
                "name": "Asset Site A",
                "domain": "http://asset-a.local",
                "company_id": cls.company_a.id,
            }
        )
        cls.site_b = cls.env["website"].create(
            {
                "name": "Asset Site B",
                "domain": "http://asset-b.local",
                "company_id": cls.company_a.id,
            }
        )
        cls.site_c = cls.env["website"].create(
            {
                "name": "Asset Site C (Other Co)",
                "domain": "http://asset-c.local",
                "company_id": cls.company_b.id,
            }
        )

        designer_group = cls.env.ref("website.group_website_designer")
        internal_group = cls.env.ref("base.group_user")
        cls.designer_co_a = cls.env["res.users"].create(
            {
                "name": "Asset Designer Co A",
                "login": "mh_asset_designer_co_a",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [(6, 0, [internal_group.id, designer_group.id])],
            }
        )
        cls.non_designer = cls.env["res.users"].create(
            {
                "name": "Asset Non Designer",
                "login": "mh_asset_non_designer",
                "company_id": cls.company_a.id,
                "company_ids": [(6, 0, [cls.company_a.id])],
                "groups_id": [(6, 0, [internal_group.id])],
            }
        )

    # ------------------------------------------------------------------
    # Validation & Security guards
    # ------------------------------------------------------------------

    def test_invalid_website_and_unauthorized_rejected(self):
        for bad_id in (None, 0, -5, True, "1", 9999999):
            with self.assertRaises(UserError):
                self.asset_tool.website_search_assets(website_id=bad_id)

        with self.assertRaises(AccessError):
            self.asset_tool.with_user(self.non_designer).website_search_assets(
                website_id=self.site_a.id
            )
        with self.assertRaises(AccessError):
            self.asset_tool.with_user(self.designer_co_a).website_search_assets(
                website_id=self.site_c.id
            )

    def test_backend_bundles_and_arbitrary_paths_rejected(self):
        for bad_bundle in ("web.assets_backend", "web.assets_web", "web.assets_common"):
            with self.assertRaises(UserError):
                self.asset_tool.website_search_assets(
                    website_id=self.site_a.id, bundle=bad_bundle
                )
            with self.assertRaises(UserError):
                self.asset_tool.website_save_asset(
                    website_id=self.site_a.id,
                    operation="create",
                    file_type="js",
                    path="/website/static/src/js/bad_bundle.js",
                    bundle=bad_bundle,
                    content="console.log('x');",
                    confirm=False,
                )

        bad_paths = [
            "/../etc/passwd.js",
            "https://evil.example.com/inject.js",
            "//evil.example.com/inject.js",
            "/web/assets/1/web.assets_frontend.min.js",
            "/website/static/src/js/foo.min.js",
            "/website/static/src/js/nonexistent_module_file.js",
        ]
        for bp in bad_paths:
            with self.assertRaises(UserError, msg=f"Path {bp} should be rejected"):
                self.asset_tool.website_get_asset(
                    website_id=self.site_a.id,
                    path=bp,
                    bundle="web.assets_frontend",
                )

    # ------------------------------------------------------------------
    # Create new JS, SCSS, and CSS files for Site A (isolated from Site B)
    # ------------------------------------------------------------------

    def test_create_new_js_scss_css_assets_for_site_a_only(self):
        # 1. Create JS file (preview then confirm)
        js_src = (
            "/** @odoo-module **/\n"
            "window.__mhSiteACustomJs = 'site-a-v1';\n"
        )
        js_preview = self.asset_tool.website_save_asset(
            website_id=self.site_a.id,
            operation="create",
            file_type="js",
            path="/website/static/src/js/mh_site_a_widget.js",
            bundle="web.assets_frontend",
            content=js_src,
            confirm=False,
        )
        self.assertEqual(js_preview["status"], "preview")
        self.assertFalse(js_preview["persisted"])
        self.assertEqual(
            self.env["ir.asset"].search_count(
                [("path", "=", js_preview["path"]), ("website_id", "=", self.site_a.id)]
            ),
            0,
        )

        js_created = self.asset_tool.website_save_asset(
            website_id=self.site_a.id,
            operation="create",
            file_type="js",
            path="/website/static/src/js/mh_site_a_widget.js",
            bundle="web.assets_frontend",
            content=js_src,
            confirm=True,
        )
        self.assertTrue(js_created["persisted"])
        js_att = self.env["ir.attachment"].browse(js_created["attachment_id"])
        js_asset = self.env["ir.asset"].browse(js_created["asset_id"])
        self.assertEqual(js_att.website_id.id, self.site_a.id)
        self.assertEqual(js_asset.website_id.id, self.site_a.id)
        self.assertEqual(js_att.mimetype, "text/javascript")

        # Native Website Resource Editor URL parser recognizes it as customized
        url_data = self.env["web_editor.assets"]._get_data_from_url(js_created["path"])
        self.assertTrue(url_data)
        self.assertTrue(url_data["customized"])

        # 2. Create SCSS file
        scss_src = ".mh-site-a-banner { color: #123456; }\n"
        scss_created = self.asset_tool.website_save_asset(
            website_id=self.site_a.id,
            operation="create",
            file_type="scss",
            path="/website/static/src/scss/mh_site_a_theme.scss",
            bundle="web.assets_frontend",
            content=scss_src,
            confirm=True,
        )
        self.assertTrue(scss_created["persisted"])
        scss_att = self.env["ir.attachment"].browse(scss_created["attachment_id"])
        self.assertEqual(scss_att.website_id.id, self.site_a.id)
        self.assertEqual(scss_att.mimetype, "text/scss")
        self.assertTrue(
            self.env["web_editor.assets"]._get_data_from_url(scss_created["path"])["customized"]
        )

        # 3. Create CSS file
        css_src = ".mh-site-a-css-only { border-width: 2px; }\n"
        css_created = self.asset_tool.website_save_asset(
            website_id=self.site_a.id,
            operation="create",
            file_type="css",
            path="/website/static/src/css/mh_site_a_extra.css",
            bundle="web.assets_frontend",
            content=css_src,
            sequence=25,
            confirm=True,
        )
        self.assertTrue(css_created["persisted"])
        css_att = self.env["ir.attachment"].browse(css_created["attachment_id"])
        css_asset = self.env["ir.asset"].browse(css_created["asset_id"])
        self.assertEqual(css_att.website_id.id, self.site_a.id)
        self.assertEqual(css_att.mimetype, "text/css")
        self.assertEqual(css_asset.sequence, 25)

        # Duplicate create must be rejected
        with self.assertRaises(UserError):
            self.asset_tool.website_save_asset(
                website_id=self.site_a.id,
                operation="create",
                file_type="css",
                path="/website/static/src/css/mh_site_a_extra.css",
                bundle="web.assets_frontend",
                content=css_src,
                confirm=True,
            )

        # Source round-trip & search on Site A
        got_js = self.asset_tool.website_get_asset(
            website_id=self.site_a.id, asset_id=js_created["asset_id"]
        )
        self.assertEqual(got_js["content"], js_src)
        self.assertEqual(got_js["ownership"], "site_specific")

        search_a = self.asset_tool.website_search_assets(
            website_id=self.site_a.id,
            query="mh_site_a_",
            custom_only=True,
        )
        self.assertEqual(search_a["count"], 3)

        # Site B must NOT see Site A's custom assets or load them in its bundle
        search_b = self.asset_tool.website_search_assets(
            website_id=self.site_b.id,
            query="mh_site_a_",
            custom_only=True,
        )
        self.assertEqual(search_b["count"], 0)

        paths_a = {
            p
            for p, *_ in self.env["ir.asset"]._get_asset_paths(
                "web.assets_frontend", {"website_id": self.site_a.id}
            )
        }
        paths_b = {
            p
            for p, *_ in self.env["ir.asset"]._get_asset_paths(
                "web.assets_frontend", {"website_id": self.site_b.id}
            )
        }
        self.assertIn(js_created["path"], paths_a)
        self.assertIn(scss_created["path"], paths_a)
        self.assertIn(css_created["path"], paths_a)
        self.assertNotIn(js_created["path"], paths_b)
        self.assertNotIn(scss_created["path"], paths_b)
        self.assertNotIn(css_created["path"], paths_b)

        # Foreign asset_id rejected on Site B
        with self.assertRaises(AccessError):
            self.asset_tool.website_get_asset(
                website_id=self.site_b.id, asset_id=js_created["asset_id"]
            )

    # ------------------------------------------------------------------
    # Independent customization of shared module asset with identical custom URL
    # ------------------------------------------------------------------

    def test_customize_shared_module_asset_independently_on_a_and_b(self):
        module_scss = "/website/static/src/scss/options/user_values.scss"

        # Read original on A and B
        orig_a = self.asset_tool.website_get_asset(
            website_id=self.site_a.id, path=module_scss, bundle="web.assets_frontend"
        )
        orig_b = self.asset_tool.website_get_asset(
            website_id=self.site_b.id, path=module_scss, bundle="web.assets_frontend"
        )
        self.assertEqual(orig_a["origin"], "module")
        self.assertEqual(orig_b["origin"], "module")

        # Customize for Site A
        content_a = orig_a["content"] + "\n// Site A marker\n"
        prev_a = self.asset_tool.website_save_asset(
            website_id=self.site_a.id,
            operation="update",
            file_type="scss",
            path=module_scss,
            bundle="web.assets_frontend",
            content=content_a,
            confirm=False,
        )
        app_a = self.asset_tool.website_save_asset(
            website_id=self.site_a.id,
            operation="update",
            file_type="scss",
            path=module_scss,
            bundle="web.assets_frontend",
            content=content_a,
            expected_revision=prev_a["expected_revision"],
            confirm=True,
        )

        # Customize SAME module asset for Site B (identical custom URL!)
        content_b = orig_b["content"] + "\n// Site B marker\n"
        prev_b = self.asset_tool.website_save_asset(
            website_id=self.site_b.id,
            operation="update",
            file_type="scss",
            path=module_scss,
            bundle="web.assets_frontend",
            content=content_b,
            confirm=False,
        )
        app_b = self.asset_tool.website_save_asset(
            website_id=self.site_b.id,
            operation="update",
            file_type="scss",
            path=module_scss,
            bundle="web.assets_frontend",
            content=content_b,
            expected_revision=prev_b["expected_revision"],
            confirm=True,
        )

        # Identical custom URL, distinct attachments & assets
        self.assertEqual(app_a["path"], app_b["path"])
        self.assertNotEqual(app_a["attachment_id"], app_b["attachment_id"])
        self.assertNotEqual(app_a["asset_id"], app_b["asset_id"])

        # Reading back on A vs B returns exact website-specific content!
        read_a = self.asset_tool.website_get_asset(
            website_id=self.site_a.id, path=app_a["path"], bundle="web.assets_frontend"
        )
        read_b = self.asset_tool.website_get_asset(
            website_id=self.site_b.id, path=app_b["path"], bundle="web.assets_frontend"
        )
        self.assertIn("// Site A marker", read_a["content"])
        self.assertNotIn("// Site B marker", read_a["content"])
        self.assertIn("// Site B marker", read_b["content"])
        self.assertNotIn("// Site A marker", read_b["content"])

        # Repeat update on A reuses attachment & asset without duplicates
        content_a2 = orig_a["content"] + "\n// Site A marker v2\n"
        app_a2 = self.asset_tool.website_save_asset(
            website_id=self.site_a.id,
            operation="update",
            file_type="scss",
            path=module_scss,
            bundle="web.assets_frontend",
            content=content_a2,
            expected_revision=app_a["revision"],
            confirm=True,
        )
        self.assertEqual(app_a2["attachment_id"], app_a["attachment_id"])
        self.assertEqual(
            self.env["ir.asset"].search_count(
                [("path", "=", app_a["path"]), ("website_id", "=", self.site_a.id)]
            ),
            1,
        )

        # Stale revision rejected
        with self.assertRaises(UserError):
            self.asset_tool.website_save_asset(
                website_id=self.site_a.id,
                operation="update",
                file_type="scss",
                path=module_scss,
                bundle="web.assets_frontend",
                content=content_a2,
                expected_revision=app_a["revision"],  # stale!
                confirm=True,
            )

    # ------------------------------------------------------------------
    # Malformed JS and SCSS validation & rollback (no orphan records)
    # ------------------------------------------------------------------

    def test_malformed_js_and_scss_rollback_without_orphans(self):
        bad_js_path = "/website/static/src/js/mh_broken_js.js"
        with self.assertRaises(UserError):
            self.asset_tool.website_save_asset(
                website_id=self.site_a.id,
                operation="create",
                file_type="js",
                path=bad_js_path,
                bundle="web.assets_frontend",
                content="function broken( { return 1;",
                confirm=True,
            )
        self.assertEqual(
            self.env["ir.attachment"].search_count(
                [("url", "=like", "%mh_broken_js.js")]
            ),
            0,
        )
        self.assertEqual(
            self.env["ir.asset"].search_count(
                [("path", "=like", "%mh_broken_js.js")]
            ),
            0,
        )

        bad_scss_path = "/website/static/src/scss/mh_broken_scss.scss"
        with self.assertRaises(UserError):
            self.asset_tool.website_save_asset(
                website_id=self.site_a.id,
                operation="create",
                file_type="scss",
                path=bad_scss_path,
                bundle="web.assets_frontend",
                content=".broken { color: $undefined_mh_var_9999; }",
                confirm=True,
            )
        self.assertEqual(
            self.env["ir.attachment"].search_count(
                [("url", "=like", "%mh_broken_scss.scss")]
            ),
            0,
        )
        self.assertEqual(
            self.env["ir.asset"].search_count(
                [("path", "=like", "%mh_broken_scss.scss")]
            ),
            0,
        )

    # ------------------------------------------------------------------
    # Cross-website media & redirect guard regression
    # ------------------------------------------------------------------

    def test_media_and_redirect_cross_website_guards(self):
        att_b = self.env["ir.attachment"].create(
            {
                "name": "site_b_logo.png",
                "type": "binary",
                "datas": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
                "mimetype": "image/png",
                "website_id": self.site_b.id,
            }
        )
        with self.assertRaises(AccessError):
            self.media_tool.website_get_media_info(
                attachment_id=att_b.id, website=str(self.site_a.id)
            )
        with self.assertRaises(AccessError):
            self.media_tool.website_delete_media(
                attachment_id=att_b.id, website=str(self.site_a.id)
            )

        redir_b = self.env["website.rewrite"].create(
            {
                "name": "Site B Redir",
                "url_from": "/old-b",
                "url_to": "/new-b",
                "redirect_type": "301",
                "website_id": self.site_b.id,
            }
        )
        with self.assertRaises(AccessError):
            self.redirect_tool.website_update_redirect(
                redirect_id=redir_b.id,
                name="Hijack",
                website=str(self.site_a.id),
            )
        with self.assertRaises(AccessError):
            self.redirect_tool.website_delete_redirect(
                redirect_id=redir_b.id, website=str(self.site_a.id)
            )
