# Formatted assistant messages

Assistant answers in `llm.thread` use one Markdown specification for every
provider and model. The parser runs on the server
(`llm_thread/markdown_render.py`, markdown-it-py); the browser only adds
highlighting, formulas and diagrams over the stored HTML. User messages stay
plain text.

## Supported syntax

| Format | Syntax |
|---|---|
| CommonMark | headings, `**strong**`, `*emphasis*`, quotes, `---`, inline and fenced code, ordered and unordered nested lists |
| Line break | a single newline is kept as a line break, like GitHub comments |
| Tables | GitHub pipe tables: header, delimiter row, `:--`, `:-:`, `--:`, `\|`, inline formats in cells |
| Strikethrough | `~~text~~` |
| Task list | `- [x] done`, `- [ ] open`, read only |
| Links | `[text](url)`, `<https://…>`, bare `http(s)://…`; `http`, `https`, `mailto`, `tel` and addresses on this server |
| Images | `![alt](/web/image/…)` and `/web/content/…` on this server, with the reader's own access rights |
| Footnotes | `text[^1]` and `[^1]: note` |
| Inline tags | `<u>`, `<ins>`, `<sub>`, `<sup>`, `<kbd>`, `<mark>`, without attributes |
| Collapsible section | `<details><summary>Title</summary>`, blank line, content, blank line, `</details>` |
| Emoji | Unicode emoji, and shortcodes known to the `emoji` package such as `:white_check_mark:`, `:heavy_check_mark:`, `:check_mark:`, `:x:`, `:warning:` |
| Math | `$…$` or `\(…\)` inline; `$$…$$` or `\[…\]` as a block (KaTeX syntax) |
| Diagram | fenced code with the language `mermaid`, when `mh_knowledgebase` is installed |
| Code colors | fenced code with a language known to highlight.js (common set) |

`:check*mark*` is the damaged form that older versions stored for a check mark.
It is shown as ✅.

Lists nested with two spaces under `1.` items, which models write often, are
accepted although CommonMark asks for three.

## Fallbacks

| Input | Shown as |
|---|---|
| Other HTML, scripts, attributes on the tags above | text |
| Link with another protocol (`javascript:`, `data:` …) | the link text, without a link |
| Image on another server | a link; it is never loaded |
| Unknown shortcode, `10:30:45` | unchanged text |
| `$135.00`, `\$5`, `\[note\]` | unchanged text |
| Invalid formula, or KaTeX not loaded | the formula source |
| Unknown code language | code without colors |
| Invalid diagram | the source and the parser message |
| Diagram over 50,000 characters, or no Mermaid renderer | the source |

Unfinished input while an answer is streamed follows the same rules: an open
code fence is code, a diagram is drawn when its fence closes, and an unfinished
table row waits for its line to end.

## Storage

* `body` holds the rendered HTML. The mail sanitizer checks it again on write.
* `body_json["llm_markdown"]` holds the text as the model wrote it. No column was
  added. Writing `body` without `body_json` drops it, so it cannot be stale.
* `message._llm_context_text()` returns the source, or text from the HTML for
  messages without one. Every provider formatter uses it for the history sent to
  the model.
* `message._llm_plain_text()` is the projection for SMS, MMS and the portal
  assistant. Table rows become `label: value` lines.
* `message_format()` sends the source separately as `llm_markdown`, for the
  **Copy Markdown** action.

A `Markup` body passed to `message_post()` is not parsed. Text must be passed as
`str`.

### Older messages

Nothing is rewritten in the database. When a message without a source is
displayed, `markdown_legacy.py` recognises escaped HTML, pipe tables inside
paragraphs, damaged shortcodes and unparsed Markdown, and shows them formatted.
Bodies that are already formatted are returned unchanged. Characters that older
versions removed cannot be restored.

## What the model is told

`llm.provider._get_output_instructions()` adds the syntax above to requests from
the chat, with or without an assistant. Diagrams are mentioned only when
`mh.mermaid.runtime` is in the registry. Conversations delivered by SMS or MMS
and the portal assistant set `llm_output_format="plain"` in the context, and ask
for plain text instead.

## Browser

`static/src/markdown/` contains the `LLMMarkdownBody` component. It compares the
top-level blocks of the new HTML with those on the page and replaces only the
ones that changed, so finished tables, formulas and diagrams are not drawn again.
The block still being written is enhanced after 150 ms without a change. On the
server, updates of long answers are spaced by the time one rendering takes. The
browser shows at most one chunk every 80 ms, always the newest, and applies the
final message at once.

KaTeX and highlight.js are packaged in `static/lib/` and loaded on first use
(`llm_thread.assets_math`, `llm_thread.assets_highlight`).

### Diagram renderer

Mermaid is not packaged here. Another module can register a renderer:

```js
registry.category("llm_thread.block_renderers").add("mermaid", async (container) => {
  // container holds <pre class="mermaid">source</pre>; keep it in the DOM
});
```

`mh_knowledgebase` registers its article renderer
(`static/src/mermaid/mermaid_chat.js`), so articles and chat share one library
file, one loader, one `initialize()` call, one security configuration and one SVG
check. Neither module depends on the other.

## Showcase and tests

Install `llm_dummy` and send `formatting showcase` to the *Dummy Provider*, or
build the whole conversation with `llm_dummy.showcase.create_showcase_thread(env)`.

```bash
odoo -c CONF -d DB --test-enable --stop-after-init --test-tags \
  /llm_thread:TestMarkdownRender,/llm_thread:TestMarkdownBody,/llm_thread:TestMarkdownStorage,/llm_thread:TestMarkdownLegacy,/llm_thread:TestMarkdownInstruction,/llm_thread:TestMarkdownProviders
odoo -c CONF -d DB --test-enable --stop-after-init --test-tags /llm_dummy
odoo -c CONF -d DB --test-enable --stop-after-init --test-tags /mh_knowledgebase
```

QUnit: `/web/tests?filter=Markdown body` and `/web/tests?filter=mermaid`.
