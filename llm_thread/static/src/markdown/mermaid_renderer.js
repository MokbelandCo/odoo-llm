/** @odoo-module **/

import { registry } from "@web/core/registry";
import { MERMAID_CONFIG, renderMermaid } from "@mh_web_mermaid/mermaid/mermaid_runtime";

/**
 * Render Mermaid blocks in AI chat using the shared mh_web_mermaid runtime,
 * security config, and SVG sanitizer. Oversized diagrams keep their source.
 *
 * @param {HTMLElement} container holds one `pre.mermaid`
 * @returns {Promise<void>}
 */
export function renderChatMermaid(container) {
  container.classList.add("o_mh_kb_mermaid_container");
  if (container.textContent.length > MERMAID_CONFIG.maxTextSize) {
    return Promise.resolve();
  }
  return renderMermaid(container);
}

registry.category("llm_thread.block_renderers").add("mermaid", renderChatMermaid);
