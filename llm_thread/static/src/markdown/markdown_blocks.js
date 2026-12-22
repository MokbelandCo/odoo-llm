/** @odoo-module **/

import { loadBundle } from "@web/core/assets";
import { browser } from "@web/core/browser/browser";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { copyText } from "./markdown_copy";

/**
 * Renderers for fenced blocks owned by other modules.
 *
 * Key: fence language, value: ``(container: HTMLElement) => Promise``. The
 * container holds one ``pre.<language>`` with the source, which must stay in
 * the DOM. Without a renderer the source is shown as code.
 */
export const blockRenderers = registry.category("llm_thread.block_renderers");

/** HTML each displayed block was created from. */
const SOURCES = new WeakMap();

const KATEX_OPTIONS = {
  throwOnError: true,
  trust: false,
  strict: "ignore",
  maxSize: 20,
  maxExpand: 200,
};
const MATH_CACHE_LIMIT = 300;
const HIGHLIGHT_MAX_LENGTH = 50000;
const STICKY_BOTTOM_MARGIN = 40;

const mathCache = new Map();
const bundles = {};

/** Load a lazy bundle once; a failed load may be tried again later. */
export function loadOnce(name) {
  if (!bundles[name]) {
    bundles[name] = loadBundle(name).catch((error) => {
      delete bundles[name];
      throw error;
    });
  }
  return bundles[name];
}

function parseBlocks(html) {
  const template = document.createElement("template");
  // Not a string: safe HTML (`markup`). A plain string is text, as in `t-out`.
  if (typeof html === "string") {
    template.content.append(html);
  } else {
    template.innerHTML = String(html ?? "");
  }
  // The mail sanitizer marks "> text", "--" and blockquotes as quoted email
  // text, which the mail client would hide behind a "Read more" link.
  for (const quote of template.content.querySelectorAll("span[data-o-mail-quote]")) {
    quote.replaceWith(...quote.childNodes);
  }
  for (const element of template.content.querySelectorAll("*")) {
    for (const name of element.getAttributeNames()) {
      if (name.startsWith("data-o-mail-quote")) {
        element.removeAttribute(name);
      }
    }
  }
  template.content.normalize();
  const elements = [...template.content.children];
  const root =
    elements.length === 1 && elements[0].matches(".o_llm_md") ? elements[0] : template.content;
  return [...root.childNodes].filter(
    (node) => node.nodeType === Node.ELEMENT_NODE || node.textContent.trim()
  );
}

function blockSource(node) {
  return node.nodeType === Node.ELEMENT_NODE ? node.outerHTML : `#${node.textContent}`;
}

/** Keep what the reader did in a block that is replaced by a longer version. */
function keepViewState(from, to) {
  if (from.nodeType !== Node.ELEMENT_NODE || to.nodeType !== Node.ELEMENT_NODE) {
    return () => {};
  }
  const selector = "details, .o_llm_md_table, pre";
  const list = (el) => [...(el.matches(selector) ? [el] : []), ...el.querySelectorAll(selector)];
  const before = list(from);
  const pairs = list(to).map((el, index) => [before[index], el]);
  const states = pairs
    .filter(([old, el]) => old?.tagName === el.tagName)
    .map(([old, el]) => [el, old.open, old.scrollLeft]);
  return () => {
    for (const [el, open, scrollLeft] of states) {
      if (open) {
        el.open = true;
      }
      if (scrollLeft) {
        el.scrollLeft = scrollLeft;
      }
    }
  };
}

/**
 * Show ``html`` in ``host``, replacing only the blocks that changed.
 *
 * @returns {Node[]} the new blocks
 */
export function updateBlocks(host, html) {
  const next = parseBlocks(html);
  const current = [...host.childNodes];
  let kept = 0;
  while (
    kept < current.length &&
    kept < next.length &&
    SOURCES.get(current[kept]) === blockSource(next[kept])
  ) {
    kept++;
  }
  const added = next.slice(kept);
  const restore = added.map((node, index) => {
    SOURCES.set(node, blockSource(node));
    const old = current[kept + index];
    return old ? keepViewState(old, node) : () => {};
  });
  current.slice(kept).forEach((node) => node.remove());
  host.append(...added);
  restore.forEach((apply) => apply());
  return added.filter((node) => node.nodeType === Node.ELEMENT_NODE);
}

function findAll(block, selector) {
  return [...(block.matches(selector) ? [block] : []), ...block.querySelectorAll(selector)];
}

/** Run ``change`` and stay at the end of the conversation if it was there. */
function keepAtBottom(element, change) {
  const scroller = element.closest(".o-mail-Thread");
  const sticky =
    scroller &&
    scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < STICKY_BOTTOM_MARGIN;
  change();
  if (sticky) {
    scroller.scrollTop = scroller.scrollHeight;
  }
}

/** Attributes and controls the mail sanitizer does not keep. */
export function enhanceBlock(block) {
  for (const table of findAll(block, ".o_llm_md_table")) {
    table.setAttribute("role", "region");
    table.setAttribute("aria-label", _t("Table"));
    table.setAttribute("tabindex", "0");
  }
  for (const box of findAll(block, ".o_llm_md_checkbox")) {
    box.setAttribute("role", "img");
    box.setAttribute(
      "aria-label",
      box.matches(".o_llm_md_checked") ? _t("Done") : _t("Not done")
    );
  }
  for (const image of findAll(block, "img")) {
    image.loading = "lazy";
    image.referrerPolicy = "no-referrer";
  }
  for (const pre of findAll(block, "pre")) {
    if (pre.closest(".o_llm_md_diagram")) {
      continue;
    }
    pre.setAttribute("tabindex", "0");
    addCodeCopyButton(pre);
  }
}

function addCodeCopyButton(pre) {
  if (pre.querySelector(".o_llm_md_copy_code")) {
    return;
  }
  const button = document.createElement("button");
  button.type = "button";
  button.className = "o_llm_md_copy_code btn btn-sm fa fa-clone";
  button.title = _t("Copy code");
  button.setAttribute("aria-label", _t("Copy code"));
  button.addEventListener("click", async (ev) => {
    ev.stopPropagation();
    await copyText((pre.querySelector("code") || pre).textContent);
    button.classList.replace("fa-clone", "fa-check");
    browser.setTimeout(() => button.classList.replace("fa-check", "fa-clone"), 1500);
  });
  pre.prepend(button);
}

function mathSource(element) {
  return element.textContent.trim().replace(/^\\[([]|\\[)\]]$/g, "");
}

function renderMathElement(element) {
  const source = mathSource(element);
  const displayMode = element.matches(".o_llm_md_math_display");
  const key = `${displayMode}:${source}`;
  let html = mathCache.get(key);
  if (html === undefined) {
    try {
      html = globalThis.katex.renderToString(source, { ...KATEX_OPTIONS, displayMode });
    } catch {
      html = false;
    }
    if (mathCache.size >= MATH_CACHE_LIMIT) {
      mathCache.delete(mathCache.keys().next().value);
    }
    mathCache.set(key, html);
  }
  if (html) {
    element.innerHTML = html;
    element.classList.add("o_llm_md_rendered");
  } else {
    element.classList.add("o_llm_md_math_error");
    element.title = _t("This formula could not be displayed.");
  }
}

async function renderMath(block) {
  const pending = () =>
    findAll(block, ".o_llm_md_math:not(.o_llm_md_rendered):not(.o_llm_md_math_error)");
  if (!pending().length) {
    return;
  }
  if (!globalThis.katex) {
    await loadOnce("llm_thread.assets_math");
  }
  if (block.isConnected) {
    keepAtBottom(block, () => pending().forEach(renderMathElement));
  }
}

async function renderCode(block) {
  const codes = findAll(block, "pre > code[class*='language-']").filter(
    (code) => !code.dataset.highlighted && code.textContent.length <= HIGHLIGHT_MAX_LENGTH
  );
  if (!codes.length) {
    return;
  }
  await loadOnce("llm_thread.assets_highlight");
  if (!block.isConnected) {
    return;
  }
  for (const code of codes) {
    const language = code.className.match(/language-([\w+#.-]+)/)?.[1]?.toLowerCase();
    if (!language || !globalThis.hljs.getLanguage(language)) {
      continue;
    }
    code.innerHTML = globalThis.hljs.highlight(code.textContent, {
      language,
      ignoreIllegals: true,
    }).value;
    code.dataset.highlighted = "yes";
  }
}

async function renderDiagrams(block) {
  const render = blockRenderers.get("mermaid", null);
  if (!render) {
    return;
  }
  await Promise.all(findAll(block, ".o_llm_md_diagram").map((diagram) => render(diagram)));
}

/**
 * Libraries draw over the source text, so a failure leaves it readable.
 */
export async function renderBlock(block) {
  const results = await Promise.allSettled([
    renderMath(block),
    renderCode(block),
    renderDiagrams(block),
  ]);
  for (const result of results) {
    if (result.status === "rejected") {
      console.warn("Chat formatting library unavailable:", result.reason);
    }
  }
}
