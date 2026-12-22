/** @odoo-module **/

import { Component, onWillUnmount, useEffect, useRef } from "@odoo/owl";
import { browser } from "@web/core/browser/browser";
import { enhanceBlock, renderBlock, updateBlocks } from "./markdown_blocks";

/** Quiet time before the block still being written gets highlighted. */
const SETTLE_DELAY = 150;

/** Body of an assistant message, updated in place while it streams. */
export class LLMMarkdownBody extends Component {
  static template = "llm_thread.LLMMarkdownBody";
  static props = {
    // Safe HTML from the server (`markup`), or a plain string shown as text.
    body: { optional: true },
  };

  setup() {
    this.root = useRef("root");
    this.settleTimer = null;
    useEffect(
      (body) => this.update(body),
      () => [String(this.props.body ?? ""), typeof this.props.body]
    );
    onWillUnmount(() => browser.clearTimeout(this.settleTimer));
  }

  update() {
    const host = this.root.el;
    browser.clearTimeout(this.settleTimer);
    const added = updateBlocks(host, this.props.body);
    added.forEach(enhanceBlock);
    const last = host.lastElementChild;
    const waiting = this.pendingBlock && this.pendingBlock !== last ? [this.pendingBlock] : [];
    for (const block of new Set([...waiting, ...added])) {
      if (block !== last && block.isConnected) {
        renderBlock(block);
      }
    }
    this.pendingBlock = last;
    if (last) {
      this.settleTimer = browser.setTimeout(() => {
        this.pendingBlock = null;
        renderBlock(last);
      }, SETTLE_DELAY);
    }
  }

  /** Footnote links move inside this message without changing the page URL. */
  onClick(ev) {
    const link = ev.target.closest(".o_llm_md_footnote_ref a, a.o_llm_md_footnote_back");
    if (!link) {
      return;
    }
    ev.preventDefault();
    const id = link.getAttribute("href").replace(/^.*#/, "");
    const target = [...this.root.el.querySelectorAll("[data-id]")].find(
      (el) => el.dataset.id === id
    );
    if (target) {
      target.setAttribute("tabindex", "-1");
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: "nearest" });
    }
  }
}
