"""HTTP & frontend bundle smoke tests for multi-website QWeb and asset isolation."""

import re

from odoo.tests.common import HttpCase, tagged


@tagged("post_install", "-at_install")
class TestWebsiteCodeSmoke(HttpCase):
    """Verify public homepage/header, secondary page, normal & debug=assets modes on fixture sites A and B."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.view_tool = cls.env["website.tool.code.view"]
        cls.asset_tool = cls.env["website.tool.code.asset"]

        cls.site_a = cls.env["website"].create(
            {
                "name": "Smoke Fixture Site A",
                "domain": "http://smoke-a.test",
                "company_id": cls.env.company.id,
            }
        )
        cls.site_b = cls.env["website"].create(
            {
                "name": "Smoke Fixture Site B",
                "domain": "http://smoke-b.test",
                "company_id": cls.env.company.id,
            }
        )

        # Create published secondary pages on both sites
        res_a = cls.site_a.with_context(website_id=cls.site_a.id).new_page(
            name="Smoke Services A", add_menu=True
        )
        cls.page_a = cls.env["website.page"].browse(res_a["page_id"])
        cls.page_a.write({"url": "/smoke-services", "is_published": True})

        res_b = cls.site_b.with_context(website_id=cls.site_b.id).new_page(
            name="Smoke Services B", add_menu=True
        )
        cls.page_b = cls.env["website.page"].browse(res_b["page_id"])
        cls.page_b.write({"url": "/smoke-services", "is_published": True})

    def _get_with_host(self, path, host):
        return self.url_open(path, headers={"Host": host})

    def test_public_pages_header_cow_and_assets_normal_and_debug_modes(self):
        # 1. Customize native shared header view (website.header_text_element or website.layout) for Site A only
        header_info = self.view_tool.website_get_view(
            website_id=self.site_a.id,
            key="website.layout",
            include_inheritance=False,
        )
        # Create an inherited extension on website.layout for Site A so it renders on every page of Site A
        ext_arch = (
            '<xpath expr="//main" position="before">'
            '<div id="mh_smoke_header_a" class="mh-smoke-a-header">Smoke Header Site A Only</div>'
            "</xpath>"
        )
        self.view_tool.website_save_view(
            website_id=self.site_a.id,
            operation="create",
            key="website.mh_smoke_site_a_header_ext",
            name="Smoke Site A Header Ext",
            inherit_key=header_info["key"],
            mode="extension",
            arch=ext_arch,
            confirm=True,
        )

        # 2. Add site-scoped CSS and JS to Site A only
        css_res = self.asset_tool.website_save_asset(
            website_id=self.site_a.id,
            operation="create",
            file_type="css",
            path="/website/static/src/css/mh_smoke_site_a.css",
            bundle="web.assets_frontend",
            content=".mh-smoke-a-header { background-color: #eef6ff; padding: 4px; }\n",
            confirm=True,
        )
        js_res = self.asset_tool.website_save_asset(
            website_id=self.site_a.id,
            operation="create",
            file_type="js",
            path="/website/static/src/js/mh_smoke_site_a.js",
            bundle="web.assets_frontend",
            content=(
                "/** @odoo-module **/\n"
                "window.__mhSmokeSiteALoaded = true;\n"
            ),
            confirm=True,
        )

        # 3. Smoke test Homepage and Secondary Page in Normal & debug=assets modes for Site A and Site B
        for url in ("/", "/smoke-services", "/?debug=assets", "/smoke-services?debug=assets"):
            resp_a = self._get_with_host(url, "smoke-a.test")
            resp_b = self._get_with_host(url, "smoke-b.test")
            self.assertEqual(resp_a.status_code, 200, f"Site A {url} failed")
            self.assertEqual(resp_b.status_code, 200, f"Site B {url} failed")

            body_a = resp_a.text
            body_b = resp_b.text

            # Header customization renders ONLY on Site A
            self.assertIn("Smoke Header Site A Only", body_a)
            self.assertNotIn("Smoke Header Site A Only", body_b)

            # Verify website-scoped frontend bundle URLs are distinct and serve isolated CSS/JS
            css_urls_a = re.findall(r'href="(/web/assets/\d+/[^"]+web\.assets_frontend[^"]*\.css)"', body_a)
            css_urls_b = re.findall(r'href="(/web/assets/\d+/[^"]+web\.assets_frontend[^"]*\.css)"', body_b)
            js_urls_a = re.findall(r'src="(/web/assets/\d+/[^"]+web\.assets_frontend[^"]*\.js)"', body_a)
            js_urls_b = re.findall(r'src="(/web/assets/\d+/[^"]+web\.assets_frontend[^"]*\.js)"', body_b)

            self.assertTrue(css_urls_a, f"No frontend CSS bundle found for Site A on {url}")
            self.assertTrue(css_urls_b, f"No frontend CSS bundle found for Site B on {url}")
            self.assertTrue(js_urls_a, f"No frontend JS bundle found for Site A on {url}")
            self.assertTrue(js_urls_b, f"No frontend JS bundle found for Site B on {url}")

            # Fetch actual served CSS & JS bundles and confirm isolation
            if url in ("/", "/?debug=assets"):
                css_resp_a = self._get_with_host(css_urls_a[0], "smoke-a.test")
                css_resp_b = self._get_with_host(css_urls_b[0], "smoke-b.test")
                self.assertEqual(css_resp_a.status_code, 200)
                self.assertEqual(css_resp_b.status_code, 200)
                self.assertIn(".mh-smoke-a-header", css_resp_a.text)
                self.assertNotIn(".mh-smoke-a-header", css_resp_b.text)

                js_bodies_a = [
                    self._get_with_host(u, "smoke-a.test").text for u in js_urls_a
                ]
                js_bodies_b = [
                    self._get_with_host(u, "smoke-b.test").text for u in js_urls_b
                ]
                self.assertTrue(
                    any("__mhSmokeSiteALoaded" in body for body in js_bodies_a),
                    f"Custom JS not found in Site A bundles {js_urls_a}",
                )
                self.assertFalse(
                    any("__mhSmokeSiteALoaded" in body for body in js_bodies_b),
                    f"Site A custom JS leaked into Site B bundles {js_urls_b}",
                )
