/** @odoo-module **/

import { bodyToText } from "@llm_thread/markdown/markdown_copy";
import { LLMMarkdownBody } from "@llm_thread/markdown/markdown_body";
import {
  blockRenderers,
  enhanceBlock,
  renderBlock,
  updateBlocks,
} from "@llm_thread/markdown/markdown_blocks";
import { Component, markup, useState, xml } from "@odoo/owl";
import { getFixture, mount, nextTick } from "@web/../tests/helpers/utils";

const wrap = (html) => markup(`<div class="o_llm_md">${html}</div>`);
const table = (rows) =>
  `<div class="o_llm_md_table"><table><tbody>${rows
    .map((row) => `<tr><td>${row}</td></tr>`)
    .join("")}</tbody></table></div>`;

let host;
let savedRenderer;

function setRenderer(render) {
  if (blockRenderers.contains("mermaid")) {
    blockRenderers.remove("mermaid");
  }
  if (render) {
    blockRenderers.add("mermaid", render);
  }
}

async function show(html) {
  const added = updateBlocks(host, html);
  added.forEach(enhanceBlock);
  await Promise.all(added.map(renderBlock));
  return added;
}

QUnit.module("llm_thread > Markdown body", {
  beforeEach() {
    host = document.createElement("div");
    host.className = "o_llm_md";
    getFixture().append(host);
    savedRenderer = blockRenderers.get("mermaid", null);
    setRenderer(null);
  },
  afterEach() {
    setRenderer(savedRenderer);
  },
});

QUnit.test("only changed blocks are replaced", async (assert) => {
  await show(wrap("<h1>Title</h1><p>One</p>"));
  const [title, paragraph] = host.children;
  const added = await show(wrap("<h1>Title</h1><p>One two</p><p>Three</p>"));
  assert.strictEqual(host.children[0], title);
  assert.notStrictEqual(host.children[1], paragraph);
  assert.strictEqual(added.length, 2);
  await show(wrap("<h1>Title</h1>"));
  assert.strictEqual(host.children.length, 1);
});

QUnit.test("a growing block keeps its scroll position and open sections", async (assert) => {
  host.style.width = "200px";
  const wide = "<span style='display:inline-block;width:900px'>x</span>";
  await show(wrap(table([wide])));
  host.querySelector(".o_llm_md_table").scrollLeft = 120;
  await show(wrap(table([wide, "second"])));
  assert.strictEqual(host.querySelector(".o_llm_md_table").scrollLeft, 120);

  await show(wrap("<details><summary>S</summary><p>a</p></details>"));
  host.querySelector("details").open = true;
  await show(wrap("<details><summary>S</summary><p>a b</p></details>"));
  assert.ok(host.querySelector("details").open);
});

QUnit.test("plain strings are text and quote marks are removed", async (assert) => {
  await show("<b>not markup</b>");
  assert.strictEqual(host.textContent, "<b>not markup</b>");
  assert.notOk(host.querySelector("b"));
  await show(
    markup(
      '<div class="o_llm_md"><blockquote data-o-mail-quote-node="1"><p>' +
        '<span data-o-mail-quote="1">&gt; a</span></p></blockquote></div>'
    )
  );
  assert.strictEqual(host.innerHTML, "<blockquote><p>&gt; a</p></blockquote>");
});

QUnit.test("tables, code and checkboxes are accessible", async (assert) => {
  await show(
    wrap(
      table(["a"]) +
        '<pre><code>x = 1</code></pre><ul><li><span class="o_llm_md_checkbox ' +
        'o_llm_md_checked">☑</span> done</li></ul>'
    )
  );
  const region = host.querySelector(".o_llm_md_table");
  assert.strictEqual(region.getAttribute("role"), "region");
  assert.ok(region.getAttribute("aria-label"));
  assert.strictEqual(region.tabIndex, 0);
  const button = host.querySelector("pre button");
  assert.strictEqual(button.getAttribute("aria-label"), "Copy code");
  assert.strictEqual(button.textContent, "");
  assert.strictEqual(host.querySelector(".o_llm_md_checkbox").getAttribute("aria-label"), "Done");
});

QUnit.test("math is drawn, invalid or unsafe math stays as source", async (assert) => {
  await show(
    wrap(
      '<p><span class="o_llm_md_math">\\(\\frac{1}{2}\\)</span></p>' +
        '<div class="o_llm_md_math o_llm_md_math_display">\\[x^2\\]</div>' +
        '<p id="bad"><span class="o_llm_md_math">\\(\\frac{1}{\\)</span></p>' +
        '<p id="link"><span class="o_llm_md_math">\\(\\href{javascript:alert(1)}{x}\\)</span></p>' +
        '<p id="loop"><span class="o_llm_md_math">\\(\\def\\a{\\a\\a}\\a\\)</span></p>'
    )
  );
  assert.containsN(host, ".katex-mathml", 2 + host.querySelectorAll("#link .katex-mathml").length);
  assert.containsOnce(host, ".o_llm_md_math_display .katex-display");
  assert.strictEqual(host.querySelector("#bad").textContent, "\\(\\frac{1}{\\)");
  assert.containsNone(host, "#link a");
  assert.strictEqual(host.querySelector("#loop").textContent, "\\(\\def\\a{\\a\\a}\\a\\)");
});

QUnit.test("code is highlighted without interpreting its text", async (assert) => {
  const source = "&lt;img src=x onerror=alert(1)&gt; if (a) { return 1; }";
  await show(
    wrap(
      `<pre><code class="language-javascript">${source}</code></pre>` +
        `<pre><code class="language-nope">${source}</code></pre>`
    )
  );
  const [known, unknown] = host.querySelectorAll("code");
  assert.containsN(known, ".hljs-number", 2);
  assert.strictEqual(known.textContent, unknown.textContent);
  assert.containsNone(host, "img");
  assert.containsNone(unknown, "span");
});

QUnit.test("diagrams use the registered renderer once per block", async (assert) => {
  const diagram = (text) =>
    `<div class="o_llm_md_diagram"><pre class="mermaid">${text}</pre></div>`;
  await show(wrap(diagram("graph LR")));
  assert.strictEqual(host.textContent, "graph LR", "the source is shown without a renderer");
  host.replaceChildren();

  const calls = [];
  setRenderer(async (container) => calls.push(container.textContent));
  await show(wrap(diagram("one") + "<p>text</p>"));
  await show(wrap(diagram("one") + "<p>text more</p>" + diagram("two")));
  assert.deepEqual(calls, ["one", "two"]);

  setRenderer(() => Promise.reject(new Error("no library")));
  await show(wrap(diagram("three")));
  assert.strictEqual(host.textContent, "three");
});

QUnit.test("the component updates in place and handles footnote links", async (assert) => {
  class Parent extends Component {
    static components = { LLMMarkdownBody };
    static template = xml`<LLMMarkdownBody body="state.body"/>`;
    setup() {
      this.state = useState({ body: wrap("<p>First</p>") });
      parent = this;
    }
  }
  let parent;
  await mount(Parent, getFixture());
  const body = getFixture().querySelector(".o_llm_md_body");
  const first = body.firstChild;
  parent.state.body = wrap(
    '<p>First</p><p><sup class="o_llm_md_footnote_ref"><a href="#fn1">1</a></sup></p>' +
      '<ol><li data-id="fn1">Note</li></ol>'
  );
  await nextTick();
  assert.strictEqual(body.firstChild, first);
  const hash = window.location.hash;
  body.querySelector("sup a").click();
  assert.strictEqual(document.activeElement, body.querySelector("[data-id=fn1]"));
  assert.strictEqual(window.location.hash, hash);
});

QUnit.test("plain text copy separates table cells", (assert) => {
  const text = bodyToText(wrap("<table><tr><td>A</td><td>B</td></tr></table>"));
  assert.strictEqual(text, "A\tB");
});
