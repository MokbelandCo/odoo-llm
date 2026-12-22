"""Supported Markdown syntax, one case per format (docs/MARKDOWN.md)."""

import time

from lxml import html as lxml_html

from odoo.tests import BaseCase, tagged
from odoo.tools import html_sanitize

from ..markdown_render import (
    markdown_to_html,
    markdown_to_text,
    stabilize_partial,
)

FENCE = "```"


@tagged("post_install", "-at_install")
class TestMarkdownRender(BaseCase):
    def render(self, source):
        # As stored in mail.message.body.
        return lxml_html.fragment_fromstring(
            str(html_sanitize(markdown_to_html(source))), create_parent="div"
        )

    def assertXPath(self, source, *paths):
        root = self.render(source)
        for path in paths:
            self.assertTrue(root.xpath(path), f"{path} in {lxml_html.tostring(root)}")
        return root

    def test_text_formats(self):
        self.assertXPath(
            "# H1\n\n### H3\n\n**b** *i* ***bi*** ~~s~~ `c`\nnext\n\n> q\n> > qq\n\n---",
            "//h1[.='H1']",
            "//h3",
            "//strong[.='b']",
            "//em[.='i']",
            "//em/strong[.='bi']",
            "//s[.='s'] | //del[.='s']",
            "//code[.='c']/following-sibling::br",
            "//blockquote//blockquote",
            "//hr",
        )

    def test_identifiers_are_not_emphasis(self):
        root = self.render("my_func_name and 2 * 3 * 4")
        self.assertEqual(root.text_content().strip(), "my_func_name and 2 * 3 * 4")

    def test_nested_lists_and_tasks(self):
        self.assertXPath(
            "1. a\n  - b\n    1. c\n2. d\n\n- [x] done\n- [ ] open",
            "//ol/li/ul/li/ol/li",
            "//ol[count(li)=2]",
            "//span[contains(@class,'o_llm_md_checked')]",
            "//li[contains(.,'open')]/span[not(contains(@class,'o_llm_md_checked'))]",
        )

    def test_table_alignment_and_inline_formats(self):
        root = self.assertXPath(
            "| a | b | c |\n|:--|:-:|--:|\n| x \\| y | **b** `c` | [l](https://e.com) |\n| 1 |",
            "//th[3][contains(@style,'right')]",
            "//th[2][contains(@style,'center')]",
            "//td[1][.='x | y']",
            "//td[2]/strong",
            "//td[2]/code",
            "//td[3]/a",
        )
        self.assertEqual(len(root.xpath("//tbody/tr[2]/td")), 3)

    def test_table_in_code_stays_code(self):
        root = self.render(f"{FENCE}\n| a |\n|---|\n| :x: |\n{FENCE}")
        self.assertFalse(root.xpath("//table"))
        self.assertIn("| :x: |", root.xpath("//pre/code")[0].text)

    def test_links(self):
        root = self.assertXPath(
            "https://e.com/a_b_c. <https://e.com/x> [m](mailto:a@e.com) [i](/web#id=1)",
            "//a[@href='https://e.com/a_b_c' and @target='_blank' "
            "and contains(@rel,'noopener')]",
            "//a[@href='https://e.com/x']",
            "//a[@href='mailto:a@e.com']",
            "//a[@href='/web#id=1' and not(@target)]",
        )
        self.assertIn("a_b_c.", root.text_content())

    def test_safe_extensions(self):
        self.assertXPath(
            "H<sub>2</sub>O x<sup>2</sup> <u>u</u> <mark>m</mark> <kbd>k</kbd>\n\n"
            "<details><summary>More</summary>\n\n- **in**\n\n</details>\n\n"
            "Note[^1]\n\n[^1]: Foot",
            "//sub[.='2']",
            "//sup[.='2']",
            "//u",
            "//mark",
            "//kbd",
            "//details/summary[.='More']",
            "//details//li/strong",
            "//*[contains(@class,'o_llm_md_footnotes')]//li[@data-id='fn1']",
            "//a[@href='#fn1']",
        )

    def test_emoji(self):
        text = self.render(
            "✅ :white_check_mark: :heavy_check_mark: :check_mark: :check*mark* :x: "
            ":warning: :rocket:"
        ).text_content()
        self.assertEqual(text.split(), ["✅", "✅", "✔️", "✔️", "✅", "❌", "⚠️", "🚀"])
        self.assertIn(
            ":nope_nope: 10:30:45 a:x:b",
            self.render(":nope_nope: 10:30:45 a:x:b").text_content(),
        )
        self.assertIn(":x:", self.render("`:x:`").text_content())
        self.assertXPath("[a](https://e.com/:x:)", "//a[contains(@href,':x:')]")

    def test_math_and_prices(self):
        root = self.assertXPath(
            "Pay $135.00 or $95.00. \\(a^2\\) and $b_1$\n\n$$\n\\frac{1}{2}\n$$\n\n"
            "\\[x^2\\]\n\n\\[note\\]\n\n`$c_1$` \\$5",
            "//span[contains(@class,'o_llm_md_math')][.='\\(a^2\\)']",
            "//span[contains(@class,'o_llm_md_math')][.='\\(b_1\\)']",
            "//code[.='$c_1$']",
        )
        self.assertEqual(
            len(root.xpath("//*[contains(@class,'o_llm_md_math_display')]")), 2
        )
        self.assertIn("Pay $135.00 or $95.00.", root.text_content())
        self.assertIn("$5", root.text_content())
        self.assertIn("[note]", root.text_content())

    def test_code_and_diagram_fences(self):
        closed = f"{FENCE}mermaid\ngraph LR\n  A-->B\n{FENCE}"
        root = self.assertXPath(
            f"{FENCE}python\nx = '<b>'\n{FENCE}\n\n{closed}",
            "//pre/code[contains(@class,'language-python')]",
            "//div[contains(@class,'o_llm_md_diagram')]/pre[@class='mermaid']",
        )
        self.assertFalse(root.xpath("//b"))
        # An unfinished diagram is code until its fence closes.
        partial = self.render(closed[:-4])
        self.assertFalse(partial.xpath("//*[contains(@class,'o_llm_md_diagram')]"))
        self.assertTrue(partial.xpath("//pre/code"))

    def test_images(self):
        root = self.assertXPath(
            "![Logo](/web/image/5) ![r](https://e.com/p.png)",
            "//img[@src='/web/image/5' and @alt='Logo']",
            "//a[@href='https://e.com/p.png'][.='r']",
        )
        self.assertEqual(len(root.xpath("//img")), 1)
        for source in (
            "![x](/web/image/../session/logout)",
            "![x](data:image/svg+xml;base64,AA)",
            "![x](//e.com/a.png)",
            "![x](/web/session/logout)",
        ):
            self.assertFalse(self.render(source).xpath("//img"), source)

    def test_hostile_content_is_inert(self):
        sources = [
            "<script>alert(1)</script>",
            "<img src=x onerror=alert(1)>",
            "<iframe src=https://e.com></iframe>",
            "<u onclick=alert(1)>x</u>",
            "<details open ontoggle=alert(1)><summary>s</summary>\n\nx\n\n</details>",
            "<style>*{display:none}</style>",
            "[x](javascript:alert(1))",
            "[x](JaVaScRiPt&colon;alert(1))",
            "[x](&#106;avascript:alert(1))",
            "[x](data:text/html,<script>alert(1)</script>)",
            "[x](vbscript:a) <javascript:alert(1)>",
            "[x]: javascript:alert(1)\n\n[x]",
            "![x](javascript:alert(1))",
            '![x" onerror="alert(1)](/web/image/1 "a\\" onload=\\"b")',
            '[x](https://e.com/"onmouseover="alert(1))',
            f'{FENCE}"><script>alert(1)</script>\nx\n{FENCE}',
            f"{FENCE}mermaid\n</pre><script>alert(1)</script>\n{FENCE}",
            "$</span><script>alert(1)</script>_{x}$",
            "| <script>alert(1)</script> |\n|---|\n| <img src=x onerror=alert(1)> |",
            ":<script>alert(1)</script>:",
        ]
        for source in sources:
            for end in {len(source), len(source) // 2, len(source) - 3}:
                partial = stabilize_partial(source[:end])
                with self.subTest(source=source[:end]):
                    # Before the field sanitizer, which is a second check.
                    root = lxml_html.fragment_fromstring(
                        str(markdown_to_html(partial)), create_parent="div"
                    )
                    self.assertFalse(root.xpath("//script|//iframe|//style|//object"))
                    for element in root.iter():
                        for name, value in element.attrib.items():
                            self.assertFalse(name.startswith("on"), name)
                            if name in ("href", "src"):
                                self.assertNotRegex(
                                    value.lower(), r"^\s*(javascript|data|vbscript):"
                                )

    def test_unsafe_link_keeps_its_text(self):
        root = self.render("see [the page](javascript:alert(1)) now")
        self.assertEqual(root.text_content().strip(), "see the page now")
        self.assertFalse(root.xpath("//a[@href]"))

    def test_partial_table_is_not_shown_as_pipes(self):
        source = "Prices:\n\n| a | b |\n|---|---|\n| 1 | 2 |"
        for end in range(len(source)):
            root = lxml_html.fragment_fromstring(
                str(markdown_to_html(stabilize_partial(source[:end]))),
                create_parent="div",
            )
            self.assertNotIn("|--", root.text_content(), source[:end])

    def test_plain_text(self):
        text = markdown_to_text(
            "# Prices\n\n| Service | Price |\n|---|---|\n| **Exam** ✅ | $95.00 |\n\n"
            f"1. one\n   - [two](https://e.com)\n\n{FENCE}mermaid\nA-->B\n{FENCE}\n\n<u>u</u>"
        )
        self.assertIn("Exam ✅: $95.00", text)
        self.assertIn("two (https://e.com)", text)
        self.assertIn("[diagram]", text)
        for marker in ("**", "|", "#", "<u>", FENCE):
            self.assertNotIn(marker, text)
        wide = markdown_to_text("| N | A | B |\n|---|---|---|\n| x | 1 | 2 |")
        self.assertEqual(wide.strip(), "N: x\nA: 1\nB: 2")

    def test_large_and_adversarial_input_is_bounded(self):
        table = "| a | b |\n|---|---|\n" + "| **x** | $5.00 |\n" * 1000
        for source in (
            table,
            "*a **b " * 3000,
            "[" * 5000,
            "$a_" * 5000,
            ":a" * 10000,
            "<u>" * 3000,
            "> " * 2000 + "x",
        ):
            started = time.time()
            markdown_to_html(source)
            self.assertLess(time.time() - started, 5, source[:20])
