/** @odoo-module **/

import { registry } from "@web/core/registry";

const CHAT = ".o_LLMChatContainer";
const POPUP = ".o-llm-ChatWindow";
const THREAD = "Formatting showcase";
const BODY = ".o_llm_md_body";

function check(condition, message) {
  if (!condition) {
    throw new Error(message);
  }
}

function bodies(area) {
  return [...document.querySelectorAll(`${area} ${BODY}`)];
}

function showcase(area) {
  const body = bodies(area)
    .filter((el) => el.textContent.includes("End of showcase."))
    .pop();
  check(body, `The showcase is missing in ${area}`);
  return body;
}

const within = (inner, outer) => {
  const a = inner.getBoundingClientRect();
  const b = outer.getBoundingClientRect();
  return a.left >= b.left - 1 && a.right <= b.right + 1;
};

/** Structure of a body without what the libraries draw over the source. */
function structure(body) {
  const copy = body.cloneNode(true);
  copy.querySelectorAll(".o_mh_kb_mermaid, .o_llm_md_copy_code").forEach((el) => el.remove());
  copy.querySelectorAll("pre code").forEach((el) => (el.textContent = el.textContent));
  return [...copy.querySelectorAll("*")]
    .filter((el) => !el.closest(".o_llm_md_math > *"))
    .map((el) => el.tagName)
    .join(" ");
}

function assertSameStructure(area, message) {
  const found = structure(showcase(area)).split(" ");
  const expected = window.__showcaseStructure.split(" ");
  const at = expected.findIndex((tag, index) => tag !== found[index]);
  check(
    at < 0 && found.length === expected.length,
    `${message}: ${found.slice(at - 3, at + 5)} instead of ${expected.slice(at - 3, at + 5)}`
  );
}

function assertShowcase(area) {
  const body = showcase(area);
  const table = body.querySelector("table");
  const headers = [...table.tHead.rows[0].cells];
  check(headers.map((th) => th.textContent).join() === "Service,Prix,Note", "Header cells");
  check(table.tBodies[0].rows.length === 4, "Body rows");
  check(getComputedStyle(headers[1]).textAlign === "right", "Column alignment");
  check(parseFloat(getComputedStyle(headers[0]).paddingLeft) >= 8, "Cell padding");
  check(table.tBodies[0].rows[2].cells[0].textContent === "Suivi | lentilles", "Escaped pipe");
  check(body.querySelector("ol ul ol li"), "Three list levels");
  check(body.querySelectorAll(".o_llm_md_checkbox").length === 2, "Task list");
  check(body.querySelector("blockquote ul"), "List in a quote");
  check(body.querySelector("details summary"), "Collapsible section");
  check(body.querySelector("img.o_llm_md_image").loading === "lazy", "Image");
  check(body.querySelectorAll(".o_llm_md_math .katex").length === 2, "Two formulas");
  check(body.textContent.includes("$135.00 or $95.00"), "Prices are not math");
  check(body.querySelector("code .hljs-keyword"), "Highlighted code");
  check(body.textContent.includes("✅ ✔️ ✔️ ✅ ❌ 🚀"), "Emoji");
  check(body.textContent.includes(":not_an_emoji:"), "Unknown shortcode");
  check(body.textContent.includes("inline :x: code"), "Shortcode in code");

  // Wide content scrolls in its own box.
  const wide = [...body.querySelectorAll(".o_llm_md_table")].pop();
  check(getComputedStyle(wide).overflowX === "auto", "Table scroll");
  check(wide.tabIndex === 0 && wide.getAttribute("aria-label"), "Table keyboard access");
  for (const el of body.querySelectorAll(".o_llm_md_table, pre, .o_llm_md_math_display")) {
    check(
      el.matches(".o_mh_kb_mermaid_source") || within(el, body),
      `${el.className || el.tagName} is wider than the message`
    );
  }
  const root = document.scrollingElement;
  check(root.scrollWidth <= root.clientWidth + 1, "The page scrolls sideways");
}

function assertFallbacks(area) {
  const body = bodies(area).find((el) => el.textContent.includes("cannot be drawn"));
  check(body, "The fallback message is missing");
  check(body.textContent.includes("A[Broken"), "Diagram source is readable");
  check(body.querySelector(".o_llm_md_math_error"), "Formula source is readable");
  check(!body.querySelector("script, img, iframe, [onerror]"), "Active or remote content");
  check(!body.querySelector("a[href^='javascript']"), "Unsafe link");
  check(window.__llmXss === undefined, "Message content was executed");
}

function assertLegacy(area) {
  const body = bodies(area).find((el) => /Examen\s*\$95\.00/.test(el.textContent));
  check(body?.querySelector("table td"), "Older plain table is displayed as a table");
  check(body.textContent.includes("✅"), "Older broken shortcode");
}

registry.category("web_tour.tours").add("llm_formatting_showcase_tour", {
  test: true,
  url: "/web#action=llm_thread.action_llm_chat",
  steps: () => [
    {
      content: "Stored conversation is displayed with all formats",
      trigger: `${CHAT} .o-llm-thread-active[title="${THREAD}"]`,
      extra_trigger: `${CHAT} ${BODY}:contains(End of showcase) .katex-display`,
      run() {},
    },
    {
      content: "Check the stored messages",
      trigger: `${CHAT} ${BODY} code .hljs-keyword`,
      extra_trigger: `${CHAT} .o_llm_md_math_error`,
      run() {
        assertShowcase(CHAT);
        assertFallbacks(CHAT);
        assertLegacy(CHAT);
        window.__showcaseStructure = structure(showcase(CHAT));
        const user = [...document.querySelectorAll(`${CHAT} .o-mail-Message-body`)].find(
          (el) => el.textContent.includes("**everything** | as typed |")
        );
        check(user && !user.querySelector(BODY), "User text is not formatted");
      },
    },
    {
      content: "Ask the mocked model for the same text",
      trigger: `${CHAT} .o-llm-composer-area textarea`,
      run: "text formatting showcase",
    },
    {
      content: "Send",
      trigger: `${CHAT} .o-llm-composer-area textarea`,
      run() {
        window.__firstBlocks = new Set();
        window.__showcaseCount = bodies(CHAT).length;
        // Finished blocks must stay the same element while the answer grows.
        window.__observer = new MutationObserver(() => {
          const last = bodies(CHAT)[window.__showcaseCount];
          if (last?.querySelector("h2")) {
            window.__firstBlocks.add(last.querySelector("h1"));
          }
        });
        window.__observer.observe(document.querySelector(CHAT), {
          childList: true,
          subtree: true,
        });
        this.$anchor[0].dispatchEvent(
          new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })
        );
      },
    },
    {
      content: "The request is posted",
      trigger: `${CHAT} .o-mail-Message-body:contains(formatting showcase)`,
      isCheck: true,
    },
    {
      content: "The streamed answer matches the stored one",
      trigger: `${CHAT} .o-mail-Message:last ${BODY}:contains(End of showcase) .katex-display`,
      extra_trigger: `${CHAT} .o-mail-Message:last code .hljs-keyword`,
      run() {
        window.__observer.disconnect();
        check(bodies(CHAT).length === window.__showcaseCount + 1, "One new answer");
        check(window.__firstBlocks.size === 1, "Finished blocks were drawn again");
        assertShowcase(CHAT);
        assertSameStructure(CHAT, "Streamed and stored answers differ");
      },
    },
    {
      content: "Show the message actions",
      trigger: `${CHAT} .o-mail-Message:last`,
      run() {
        window.__copied = [];
        Object.defineProperty(navigator, "clipboard", {
          configurable: true,
          value: {
            writeText: async (text) => window.__copied.push(text),
            write: async ([item]) => window.__copied.push(item),
          },
        });
        this.$anchor[0].dispatchEvent(new MouseEvent("mouseenter"));
      },
    },
    {
      content: "Copy the formatted answer",
      trigger: `${CHAT} .o-mail-Message:last .o-mail-Message-actions [title="Copy"]`,
    },
    {
      content: "Copy the Markdown source",
      trigger: `${CHAT} .o-mail-Message:last .o-mail-Message-actions [title="Copy Markdown"]`,
      extra_trigger: ".o_notification:contains(Copied)",
    },
    {
      content: "Both copies are complete",
      trigger: ".o_notification:contains(Copied)",
      async run() {
        const [rich, source] = window.__copied;
        const html = await (await rich.getType("text/html")).text();
        const text = await (await rich.getType("text/plain")).text();
        check(html.includes("<table"), "Rich copy keeps the table");
        check(text.includes("Examen visuel général\t$95.00"), "Text copy separates cells");
        check(source.startsWith("# Formatting showcase"), "Markdown copy");
        check(source.includes("| Service | Prix | Note |"), "Markdown table source");
        const { orm, action } = odoo.__WOWL_DEBUG__.root.env.services;
        const [thread] = await orm.searchRead("llm.thread", [["name", "=", THREAD]], ["id"]);
        window.__threadId = thread.id;
        await action.doAction("base.action_partner_form");
      },
    },
    {
      content: "Open the same conversation in the popup",
      trigger: ".o_kanban_view",
      async run() {
        await odoo.__WOWL_DEBUG__.root.env.services["llm.popup_hub"].openThread(
          window.__threadId
        );
      },
    },
    {
      content: "The popup shows the same formats",
      trigger: `${POPUP} .o-mail-Message:last ${BODY}:contains(End of showcase) .katex-display`,
      extra_trigger: `${POPUP} .o-mail-Message:last code .hljs-keyword`,
      run() {
        assertShowcase(POPUP);
        assertSameStructure(POPUP, "Reopened and streamed answers differ");
      },
    },
  ],
});

registry.category("web_tour.tours").add("llm_formatting_showcase_mobile_tour", {
  test: true,
  url: "/web#action=llm_thread.action_llm_chat",
  steps: () => [
    {
      content: "Formats fit a small screen",
      trigger: `${CHAT} ${BODY}:contains(End of showcase) .katex-display`,
      extra_trigger: `${CHAT} ${BODY} code .hljs-keyword`,
      run() {
        assertShowcase(CHAT);
        const wide = [...showcase(CHAT).querySelectorAll(".o_llm_md_table")].pop();
        check(wide.scrollWidth > wide.clientWidth, "The wide table scrolls");
      },
    },
  ],
});
