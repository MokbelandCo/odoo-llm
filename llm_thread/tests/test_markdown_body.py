"""Provider-neutral Markdown in assistant messages: post, stream, reopen."""

from unittest.mock import patch

from lxml import html as lxml_html
from markupsafe import Markup

from odoo.tests import TransactionCase, tagged

SERVICES_TABLE = """Voici nos services et leurs prix :

| Service | Prix |
|:--------|-----:|
| Examen visuel général + OCT | $135.00 |
| Examen visuel général | $95.00 |
| Suivi de la vue \\| lentilles | **$60.00** ✅ |
| Autres rapports | À déterminer |

Les prix peuvent changer."""

SERVICES_ROWS = [
    ["Examen visuel général + OCT", "$135.00"],
    ["Examen visuel général", "$95.00"],
    ["Suivi de la vue | lentilles", "$60.00 ✅"],
    ["Autres rapports", "À déterminer"],
]


def parse(body):
    return lxml_html.fragment_fromstring(str(body), create_parent="div")


def text_of(element):
    return " ".join(element.text_content().split())


class MarkdownCommon(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = cls.env["llm.provider"].create(
            {
                "name": "Markdown Provider",
                "service": cls.env["llm.provider"]._selection_service()[0][0],
            }
        )
        cls.model = cls.env["llm.model"].create(
            {
                "name": "markdown-model",
                "provider_id": cls.provider.id,
                "model_use": "chat",
            }
        )
        cls.thread = cls.env["llm.thread"].create(
            {
                "name": "Markdown Thread",
                "provider_id": cls.provider.id,
                "model_id": cls.model.id,
            }
        )

    def render(self, source):
        return parse(self.thread._process_llm_body(source))

    def assertServicesTable(self, body):
        root = parse(body)
        (table,) = root.xpath(".//table")
        self.assertEqual(
            [text_of(th) for th in table.xpath("./thead/tr/th")], ["Service", "Prix"]
        )
        rows = [
            [text_of(td) for td in tr.xpath("./td")]
            for tr in table.xpath("./tbody/tr")
        ]
        self.assertEqual(rows, SERVICES_ROWS)
        for cells in table.xpath("./thead/tr") + table.xpath("./tbody/tr"):
            self.assertIn("left", cells[0].get("style", ""))
            self.assertIn("right", cells[1].get("style", ""))
        self.assertTrue(table.xpath("./tbody/tr[3]/td[2]/strong"))
        self.assertNotIn("|--", root.text_content())
        self.assertNotIn("| Service", root.text_content())


@tagged("post_install", "-at_install")
class TestMarkdownBody(MarkdownCommon):
    def _stream(self, source, size=7):
        for start in range(0, len(source), size):
            yield {"content": source[start : start + size]}

    def test_process_body_renders_services_table(self):
        self.assertServicesTable(self.thread._process_llm_body(SERVICES_TABLE))

    def test_message_post_renders_services_table(self):
        message = self.thread.message_post(
            body=SERVICES_TABLE, llm_role="assistant", author_id=False
        )
        self.assertServicesTable(message.body)

    def test_stream_final_and_reopened_history_are_identical(self):
        events = list(
            self.thread.message_post_from_stream(
                self._stream(SERVICES_TABLE), llm_role="assistant"
            )
        )
        self.assertEqual(events[0]["type"], "message_create")
        self.assertEqual(events[-1]["type"], "message_update")
        chunks = [e for e in events if e["type"] == "message_chunk"]
        self.assertGreater(len(chunks), 3)
        final = events[-1]["message"]["body"]
        self.assertServicesTable(final)

        message = self.env["mail.message"].browse(events[-1]["message"]["id"])
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertEqual(message.message_format()[0]["body"], final)

        posted = self.thread.message_post(
            body=SERVICES_TABLE, llm_role="assistant", author_id=False
        )
        self.assertEqual(posted.message_format()[0]["body"], final)

    def test_unicode_emoji_and_aliases(self):
        root = self.render(
            "✅ ✔️ ❌ ⚠️ ℹ️ ⏳ :white_check_mark: :heavy_check_mark: "
            ":check_mark: :x: :warning: :not_an_emoji:"
        )
        self.assertEqual(
            text_of(root), "✅ ✔️ ❌ ⚠️ ℹ️ ⏳ ✅ ✔️ ✔️ ❌ ⚠️ :not_an_emoji:"
        )
        self.assertFalse(root.xpath(".//em"))

    def test_markup_body_is_not_converted(self):
        body = Markup("<p>**kept** | a |</p>")
        self.assertEqual(self.thread._process_llm_body(body), body)


@tagged("post_install", "-at_install")
class TestMarkdownStorage(MarkdownCommon):
    """Raw source next to the sanitized HTML, and what reads it."""

    def _post(self, source, **kwargs):
        return self.thread.message_post(
            body=source, llm_role="assistant", author_id=False, **kwargs
        )

    def test_raw_source_is_kept_and_sent_separately(self):
        source = "# Titre\n\n- a\n    - b\n\n```py\nx = 1\n```\n"
        message = self._post(source)
        self.assertEqual(message._llm_markdown_source(), source)
        self.assertEqual(message._llm_context_text(), source)
        vals = message.message_format()[0]
        self.assertEqual(vals["llm_markdown"], source)
        self.assertFalse(vals["body_json"])

    def test_source_keeps_tool_calls(self):
        calls = [{"id": "c1", "type": "function", "function": {"name": "n"}}]
        message = self._post("Text **b**", body_json={"tool_calls": calls})
        self.assertEqual(message.get_tool_calls(), calls)
        vals = message.message_format()[0]
        self.assertEqual(vals["body_json"], {"tool_calls": calls})
        self.assertEqual(vals["llm_markdown"], "Text **b**")

    def test_body_edit_drops_stale_source(self):
        message = self._post("Old **text**")
        message.write({"body": Markup("<p>New text</p>")})
        self.assertFalse(message._llm_markdown_source())
        self.assertEqual(message._llm_context_text().strip(), "New text")

    def test_user_message_is_not_rendered(self):
        message = self.thread.message_post(body="**a** | b |", llm_role="user")
        self.assertNotIn("<strong>", message.body)
        self.assertFalse(message._llm_markdown_source())
        self.assertFalse(message.message_format()[0].get("llm_markdown"))

    def test_other_model_messages_are_untouched(self):
        partner = self.env["res.partner"].create({"name": "P"})
        message = partner.message_post(body=Markup("<p>:x: | a |</p>"))
        self.assertEqual(message.message_format()[0]["body"], message.body)
        self.assertIn(":x: | a |", message.body)

    def test_plain_text_projection(self):
        message = self._post(SERVICES_TABLE)
        text = message._llm_plain_text()
        self.assertIn("Examen visuel général + OCT: $135.00", text)
        self.assertIn("Autres rapports: À déterminer", text)
        self.assertNotIn("|--", text)
        self.assertNotIn("<", text)
        self.assertNotIn("**", text)

    def test_long_stream_is_throttled_and_finishes_complete(self):
        rows = "".join(f"| Service {i} | ${i}.00 |\n" for i in range(400))
        source = "| Service | Prix |\n|---|--:|\n" + rows
        chunks = [{"content": source[i : i + 20]} for i in range(0, len(source), 20)]
        events = list(self.thread.message_post_from_stream(iter(chunks), "assistant"))
        rendered = [e for e in events if e["type"] == "message_chunk"]
        self.assertLess(len(rendered), len(chunks))
        root = parse(events[-1]["message"]["body"])
        self.assertEqual(len(root.xpath(".//tbody/tr")), 400)

    def test_stream_error_keeps_received_text(self):
        events = list(
            self.thread.message_post_from_stream(
                iter([{"content": "Part **one**"}, {"error": "boom"}]), "assistant"
            )
        )
        self.assertEqual(events[-1], {"type": "error", "error": "boom"})
        message = self.thread.message_ids.filtered(lambda m: m.llm_role)[0]
        self.assertEqual(message._llm_markdown_source(), "Part **one**")


@tagged("post_install", "-at_install")
class TestMarkdownLegacy(MarkdownCommon):
    """Rows stored before the renderer are recovered on read only."""

    def _legacy(self, body):
        message = self.thread.message_post(
            body=Markup("<p>x</p>"), llm_role="assistant", author_id=False
        )
        message.write({"body": Markup(body)})
        self.env.flush_all()
        self.env.invalidate_all()
        return message

    def test_pipe_table_in_paragraph(self):
        body = (
            "<p>Voici&nbsp;:</p>\n<p>| Service | Prix |\n|:---|---:|\n"
            "| Examen <strong>général</strong> | $95.00 |</p>\n<p>Fin</p>"
        )
        message = self._legacy(body)
        stored = message.body
        root = parse(message.message_format()[0]["body"])
        self.assertEqual(
            [text_of(td) for td in root.xpath(".//tbody/tr/td")],
            ["Examen général", "$95.00"],
        )
        self.assertTrue(root.xpath(".//td/strong"))
        self.assertIn("Fin", root.text_content())
        self.env.invalidate_all()
        self.assertEqual(message.body, stored)
        self.assertFalse(message.message_format()[0]["llm_markdown"])

    def test_demojized_shortcodes(self):
        message = self._legacy(
            "<p>:check<em>mark</em>button: ok :warning: "
            "<code>:warning:</code> <em>kept</em> a:b:c</p>"
        )
        root = parse(message.message_format()[0]["body"])
        self.assertEqual(text_of(root), "✅ ok ⚠️ :warning: kept a:b:c")

    def test_escaped_html_body(self):
        message = self._legacy(
            "&lt;p&gt;Bonjour &lt;strong&gt;vous&lt;/strong&gt;"
            "&lt;script&gt;alert(1)&lt;/script&gt;&lt;/p&gt;\n"
        )
        root = parse(message.message_format()[0]["body"])
        self.assertTrue(root.xpath(".//strong"))
        self.assertFalse(root.xpath(".//script"))

    def test_raw_markdown_body(self):
        message = self._legacy("<p># Titre\n\n- **un**\n- deux</p>")
        root = parse(message.message_format()[0]["body"])
        self.assertTrue(root.xpath(".//h1"))
        self.assertEqual(len(root.xpath(".//li")), 2)

    def test_valid_html_is_unchanged(self):
        for body in (
            "<h2>Titre</h2><p>a <strong>b</strong> | c</p><ul><li>x</li></ul>",
            "<table><tbody><tr><td>| a | b |</td></tr></tbody></table>",
            "<pre><code>| a | b |\n|---|---|\n| 1 | 2 |</code></pre>",
        ):
            with self.subTest(body=body):
                message = self._legacy(body)
                self.assertEqual(message.message_format()[0]["body"], message.body)


@tagged("post_install", "-at_install")
class TestMarkdownInstruction(MarkdownCommon):
    def _system_text(self, prepend, **context):
        provider = self.provider.with_context(**context)
        return str(provider._prepare_prepend_messages(prepend, None))

    def test_chat_ui_is_told_what_renders(self):
        text = self._system_text([], llm_record_links=True)
        self.assertIn("Markdown", text)
        self.assertIn("table", text)
        self.assertEqual(
            "mermaid" in text.lower(), "mh.mermaid.runtime" in self.env
        )

    def test_other_callers_are_unchanged(self):
        self.assertNotIn("Markdown", self._system_text([]))

    def test_plain_channel_instruction(self):
        text = self._system_text([], llm_output_format="plain")
        self.assertIn("plain text", text)
        self.assertNotIn("mermaid", text.lower())

    def test_mermaid_capability(self):
        cls = type(self.env["llm.thread"])
        for available in (True, False):
            with self.subTest(available=available), patch.object(
                cls, "_llm_diagrams_available", return_value=available
            ):
                text = self._system_text([], llm_record_links=True).lower()
                self.assertEqual("mermaid" in text, available)
