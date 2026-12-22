/** @odoo-module **/

import { registry } from "@web/core/registry";
import { getFixture } from "@web/../tests/helpers/utils";
import {
  MERMAID_CONFIG,
  resetMermaidLoaderForTests,
  setMermaidLoaderForTests,
} from "@mh_web_mermaid/mermaid/mermaid_runtime";
import { renderChatMermaid } from "@llm_thread/markdown/mermaid_renderer";

function diagram(source) {
  const container = document.createElement("div");
  container.className = "o_llm_md_diagram";
  const pre = document.createElement("pre");
  pre.className = "mermaid";
  pre.textContent = source;
  container.append(pre);
  getFixture().append(container);
  return container;
}

QUnit.module("llm_thread > Mermaid in chat", {
  afterEach: () => resetMermaidLoaderForTests(),
});

QUnit.test("the shared Mermaid renderer is registered for chat", (assert) => {
  const renderers = registry.category("llm_thread.block_renderers");
  assert.strictEqual(renderers.get("mermaid"), renderChatMermaid);
});

QUnit.test("chat diagrams get unique ids and sanitize SVG", async (assert) => {
  const ids = [];
  setMermaidLoaderForTests(() => ({
    async render(id, source) {
      ids.push(id);
      if (source === "bad") {
        throw new Error("Parse error");
      }
      return {
        svg: `<svg xmlns="http://www.w3.org/2000/svg" id="${id}"><script>1</script></svg>`,
      };
    },
  }));
  const good = diagram("graph LR");
  const other = diagram("graph LR");
  const bad = diagram("bad");
  await Promise.all([good, other, bad].map(renderChatMermaid));
  assert.strictEqual(new Set(ids).size, 3);
  assert.containsOnce(good, "svg");
  assert.containsNone(good, "script");
  assert.strictEqual(bad.querySelector("pre").textContent, "bad");
});

QUnit.test("oversized diagrams stay as source without calling Mermaid", async (assert) => {
  let called = 0;
  setMermaidLoaderForTests(() => ({
    async render() {
      called += 1;
      return { svg: "<svg></svg>" };
    },
  }));
  const huge = diagram("x".repeat(MERMAID_CONFIG.maxTextSize + 10));
  await renderChatMermaid(huge);
  assert.strictEqual(called, 0);
  assert.containsNone(huge, "svg");
});
