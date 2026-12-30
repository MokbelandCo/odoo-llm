/** @odoo-module **/

import { registry } from "@web/core/registry";

/**
 * mh_web_tour replaces Odoo's tour engine: it types with `edit` instead of `text`,
 * ignores `extra_trigger` and does not click on steps without `run`.
 * The steps below work with both engines.
 */

const CHAT = ".o_LLMChatContainer";
const POPUP = ".o-llm-ChatWindow";
const SUMMARY = ".o_llm_tool_run_summary";
const AUDIT = "8 tools ran · 6 successful · 2 failed";
const SETTLED = [
  AUDIT,
  "1 tool ran · 1 successful",
  "4 tool calls · 1 successful · 1 denied · 1 cancelled · 1 blocked",
];
const WAITING = "2 tools ran · 2 successful";
let summaryTop;
const row = (id) => `.o_llm_tool_row[data-tool-call-id="${id}"]`;

function assert(condition, message) {
  if (!condition) {
    throw new Error(`Tool runs tour failed: ${message}`);
  }
}

function assertEqual(actual, expected, message) {
  assert(
    JSON.stringify(actual) === JSON.stringify(expected),
    `${message}: ${JSON.stringify(actual)}`
  );
}

const isShown = (el) => el.getClientRects().length > 0;
const all = (scope, selector) => [...document.querySelector(scope).querySelectorAll(selector)];
const summaryTexts = (scope) =>
  all(scope, SUMMARY)
    .filter(isShown)
    .map((el) => el.textContent.trim());
const shownRows = (scope) =>
  all(scope, ".o_llm_tool_row")
    .filter(isShown)
    .map((el) => el.dataset.toolCallId);

function assertNoOverflow(scope) {
  const area = document.querySelector(`${scope} .o-llm-thread-area`);
  assert(area.scrollWidth <= area.clientWidth + 1, "the thread overflows horizontally");
  const right = area.getBoundingClientRect().right;
  for (const el of all(scope, `${SUMMARY}, .o_llm_tool_row`).filter(isShown)) {
    assert(el.getBoundingClientRect().right <= right + 1, `clipped: ${el.textContent}`);
  }
}

function services() {
  return odoo.__WOWL_DEBUG__.root.env.services;
}

const activeThread = () => services()["llm.store"].activeLLMThread;

function setStatus(callId, values) {
  const message = activeThread().messages.find((m) => m.body_json?.tool_call_id === callId);
  message.body_json = { ...message.body_json, ...values };
}

registry.category("web_tour.tours").add("llm_thread_tool_runs_tour", {
  test: true,
  steps: () => [
    {
      content: "Ready for: Finished runs of the history open collapsed",
      trigger: `${CHAT} ${row("wait_2")} .o_llm_tool_approve_btn`,
      isCheck: true,
    },
    {
      content: "Finished runs of the history open collapsed",
      trigger: `${CHAT} ${SUMMARY}:contains(${AUDIT})`,
      run() {
        assertEqual(summaryTexts(CHAT), SETTLED, "summaries");
        assertEqual(shownRows(CHAT), ["wait_1", "wait_2"], "rows waiting for approval");
        const text = document.querySelector(CHAT).innerText;
        const order = [
          "Audit the partner records",
          AUDIT,
          "Audit finished.",
          "Checking one record first.",
          SETTLED[1],
          "Interim finding.",
          SETTLED[2],
          "Nothing was updated.",
          "Please approve the update.",
        ].map((part) => text.indexOf(part));
        assert(!order.includes(-1), "a text is hidden");
        assertEqual(order, [...order].sort((a, b) => a - b), "order of texts and runs");
        const [summary] = all(CHAT, SUMMARY);
        assert(summary.tagName === "BUTTON", "the summary must be a native button");
        assert(summary.getAttribute("aria-expanded") === "false", "collapsed by default");
        assert(summary.querySelector(".fa-exclamation-circle"), "failure icon");
        assert(summary.getBoundingClientRect().height <= 32, "the summary is one small line");
        const gap =
          summary.closest(".o-mail-Message").nextElementSibling.getBoundingClientRect().top -
          summary.getBoundingClientRect().bottom;
        assert(gap <= 24, `hidden messages leave a gap of ${gap}px`);
        assertNoOverflow(CHAT);
      },
    },
    {
      content: "Expand the run while the thread is at the bottom",
      trigger: `${CHAT} ${SUMMARY}:contains(${AUDIT})`,
      run() {
        activeThread().scrollTop = "bottom";
        const [summary] = all(CHAT, SUMMARY);
        summaryTop = summary.getBoundingClientRect().top;
        // The click helper of mh_web_tour is asynchronous: the thread could scroll first.
        summary.click();
      },
    },
    {
      content: "The eight rows show in their original order",
      trigger: `${CHAT} ${SUMMARY}[aria-expanded=true]:contains(${AUDIT})`,
      run() {
        assertEqual(
          shownRows(CHAT).slice(0, 8),
          [1, 2, 3, 4, 5, 6, 7, 8].map((n) => `run_${n}`),
          "expanded rows"
        );
        assert(shownRows(CHAT).length === 10, "other runs stay collapsed");
        const top = all(CHAT, SUMMARY)[0].getBoundingClientRect().top;
        assert(Math.abs(top - summaryTop) < 2, `the summary moved by ${top - summaryTop}px`);
        const lefts = ["run_1", "run_8"].map(
          (id) => document.querySelector(`${CHAT} ${row(id)}`).getBoundingClientRect().left
        );
        assert(Math.abs(lefts[0] - lefts[1]) < 1, "rows of all rounds share one indent");
      },
    },
    { content: "Expand a failed child", trigger: `${CHAT} ${row("run_2")} .o_llm_tool_row_toggle`, run: "click" },
    {
      content: "Ready for: Expand a child of the second round",
      trigger: `${CHAT} ${row("run_2")} .o_llm_tool_row_details:contains(Synthetic failure of run_2)`,
      isCheck: true,
    },
    {
      content: "Expand a child of the second round",
      trigger: `${CHAT} ${row("run_6")} .o_llm_tool_row_toggle`,
      run: "click",
    },
    {
      content: "Ready for: Collapse the run",
      trigger: `${CHAT} ${row("run_6")} .o_llm_tool_row_details:contains(run_6)`,
      isCheck: true,
    },
    {
      content: "Collapse the run",
      trigger: `${CHAT} ${SUMMARY}:contains(${AUDIT})`,
      run: "click",
    },
    {
      content: "Only the summary is left; open it again",
      trigger: `${CHAT} ${SUMMARY}[aria-expanded=false]:contains(${AUDIT})`,
      run(actions) {
        assertEqual(shownRows(CHAT), ["wait_1", "wait_2"], "rows after collapsing");
        actions.click();
      },
    },
    {
      content: "Ready for: Children kept their own state and collapse independently",
      trigger: `${CHAT} ${row("run_2")} .o_llm_tool_row_details`,
      isCheck: true,
    },
    {
      content: "Children kept their own state and collapse independently",
      trigger: `${CHAT} ${row("run_6")} .o_llm_tool_row_toggle[aria-expanded=true]`,
      run: "click",
    },
    {
      content: "Ready for: One child is closed, its sibling is not. The approval is now decided",
      trigger: `${CHAT} ${row("run_2")} .o_llm_tool_row_details`,
      isCheck: true,
    },
    {
      content: "One child is closed, its sibling is not. The approval is now decided",
      trigger: `${CHAT} ${row("run_6")} .o_llm_tool_row_toggle[aria-expanded=false]`,
      run() {
        services()["llm.store"].streamingThreads.add(activeThread().id);
        setStatus("wait_2", { status: "executing" });
      },
    },
    {
      content: "A running call keeps the rows of its turn",
      trigger: `${CHAT} ${row("wait_2")} .o_llm_tool_row_status--running`,
      run() {
        assertEqual(shownRows(CHAT).slice(8), ["wait_1", "wait_2"], "running rows");
        assertEqual(summaryTexts(CHAT), SETTLED, "older runs stay settled");
        setStatus("wait_2", { status: "completed", result: { updated: true } });
      },
    },
    {
      content: "Still streaming: another round may come, open the finished child",
      trigger: `${CHAT} ${row("wait_2")} .o_llm_tool_row_toggle:contains(Completed)`,
      run(actions) {
        assertEqual(summaryTexts(CHAT), SETTLED, "no summary while streaming");
        actions.click();
      },
    },
    {
      content: "The turn ends",
      trigger: `${CHAT} ${row("wait_2")} .o_llm_tool_row_details`,
      run: () => services()["llm.store"].streamingThreads.delete(activeThread().id),
    },
    {
      content: "Ready for: The last run collapsed; the user's expanded run did not",
      trigger: `${CHAT} ${SUMMARY}[aria-expanded=true]:contains(${AUDIT})`,
      isCheck: true,
    },
    {
      content: "The last run collapsed; the user's expanded run did not",
      trigger: `${CHAT} ${SUMMARY}[aria-expanded=false]:contains(${WAITING})`,
      run() {
        assert(shownRows(CHAT).length === 8, "only the expanded run shows rows");
        setStatus("wait_2", { status: "awaiting_approval" });
      },
    },
    {
      content: "Ready for: A reactivated call is exposed again, with its disclosure state",
      trigger: `${CHAT} ${row("wait_2")} .o_llm_tool_row_details`,
      isCheck: true,
    },
    {
      content: "A reactivated call is exposed again, with its disclosure state",
      trigger: `${CHAT} ${row("wait_2")} .o_llm_tool_approve_btn`,
      run() {
        assertEqual(summaryTexts(CHAT), SETTLED, "no summary while approval is pending");
        setStatus("wait_2", { status: "declined" });
      },
    },
    {
      content: "A denied call settles with its own count",
      trigger: `${CHAT} ${SUMMARY}:contains(2 tool calls · 1 successful · 1 denied)`,
      isCheck: true,
    },
    {
      content: "Open the popup",
      trigger: 'button.o-llm-open-in-popup-btn[aria-label="Open in popup"]',
      run: "click",
    },
    {
      content: "The popup shows the same collapsed runs without overflow",
      trigger: `${POPUP} ${SUMMARY}:contains(${AUDIT})`,
      run(actions) {
        assert(document.querySelector(POPUP).offsetWidth <= 400, "narrow popup");
        assertEqual(summaryTexts(POPUP).slice(0, 3), SETTLED, "popup summaries");
        assertNoOverflow(POPUP);
        actions.click();
      },
    },
    {
      content: "Expand a child in the popup",
      trigger: `${POPUP} ${row("run_8")} .o_llm_tool_row_toggle`,
      run: "click",
    },
    {
      content: "Expanded rows fit the popup",
      trigger: `${POPUP} ${row("run_8")} .o_llm_tool_row_details`,
      run: () => assertNoOverflow(POPUP),
    },
  ],
});
