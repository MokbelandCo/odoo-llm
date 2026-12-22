/** @odoo-module **/

import { browser } from "@web/core/browser/browser";

function copyWithSelection(text) {
  const area = document.createElement("textarea");
  area.value = text;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.append(area);
  area.select();
  const copied = document.execCommand("copy");
  area.remove();
  if (!copied) {
    throw new Error("Copy is not available");
  }
}

/** Copy text; also works on plain HTTP, where the clipboard API is missing. */
export async function copyText(text) {
  if (browser.navigator.clipboard?.writeText) {
    await browser.navigator.clipboard.writeText(text);
  } else {
    copyWithSelection(text);
  }
}

/** Text of a rendered body as the reader sees it, with tabs between cells. */
export function bodyToText(html) {
  const holder = document.createElement("div");
  holder.className = "o_llm_md o_llm_md_copy_holder";
  holder.innerHTML = String(html ?? "");
  document.body.append(holder);
  const text = holder.innerText;
  holder.remove();
  return text.trim();
}

/** Copy a rendered body as rich text, with a plain text alternative. */
export async function copyBody(html) {
  const text = bodyToText(html);
  const clipboard = browser.navigator.clipboard;
  if (clipboard?.write && window.ClipboardItem) {
    await clipboard.write([
      new window.ClipboardItem({
        "text/html": new Blob([String(html)], { type: "text/html" }),
        "text/plain": new Blob([text], { type: "text/plain" }),
      }),
    ]);
  } else {
    await copyText(text);
  }
}
