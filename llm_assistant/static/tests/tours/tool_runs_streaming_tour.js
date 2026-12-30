/** @odoo-module **/

import { registry } from "@web/core/registry";

const CHAT = ".o_LLMChatContainer";
const SUMMARY = `${CHAT} .o_llm_tool_run_summary`;
const REPLY = "Both rounds are done.";
const row = (id) => `${CHAT} .o_llm_tool_row[data-tool-call-id="${id}"]`;

let observer;
let earlySummary = false;

/**
 * mh_web_tour replaces Odoo's tour engine: it types with `edit` instead of `text`,
 * ignores `extra_trigger` and does not click on steps without `run`.
 * The steps below work with both engines.
 */
function typeText(text) {
  return (helpers) => (helpers.edit ? helpers.edit(text) : helpers.text(text));
}

registry.category("web_tour.tours").add("llm_assistant_tool_runs_streaming_tour", {
  test: true,
  steps: () => [
    {
      content: "Type a request",
      trigger: `${CHAT} .o-mail-Composer-input`,
      run: typeText("Look everything up"),
    },
    {
      content: "Send it and watch for a summary during the stream",
      trigger: `${CHAT} .o-mail-Composer-input`,
      run() {
        const { services } = odoo.__WOWL_DEBUG__.root.env;
        const threadId = services["llm.store"].activeLLMThread.id;
        observer = new MutationObserver(() => {
          if (
            document.querySelector(SUMMARY) &&
            !document.querySelector(CHAT).textContent.includes(REPLY)
          ) {
            earlySummary = true;
          }
        });
        observer.observe(document.querySelector(CHAT), { childList: true, subtree: true });
        document
          .querySelector(`${CHAT} .o-mail-Composer-input`)
          .dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
        if (!services["llm.store"].isStreamingThread(threadId)) {
          throw new Error("The request was not sent");
        }
      },
    },
    {
      content: "Ready for: Between the rounds the finished rows stay visible; open one",
      trigger: `${row("live_1")}[data-tool-status=completed]`,
      isCheck: true,
    },
    {
      content: "Between the rounds the finished rows stay visible; open one",
      trigger: `${row("live_2")}[data-tool-status=error] .o_llm_tool_row_toggle`,
      run: "click",
    },
    {
      content: "Ready for: The second round is added below",
      trigger: `${row("live_2")} .o_llm_tool_row_details`,
      isCheck: true,
    },
    {
      content: "The second round is added below",
      trigger: `${row("live_3")}[data-tool-status=completed]`,
      isCheck: true,
    },
    {
      content: "Ready for: The finished turn collapses both rounds into one summary",
      trigger: `${CHAT} .o-mail-Message:contains(${REPLY})`,
      isCheck: true,
    },
    {
      content: "The finished turn collapses both rounds into one summary",
      trigger: `${SUMMARY}[aria-expanded=false]:contains(3 tools ran · 2 successful · 1 failed)`,
      run(actions) {
        observer.disconnect();
        if (earlySummary) {
          throw new Error("The run collapsed before the turn was finished");
        }
        if (document.querySelectorAll(SUMMARY).length !== 1) {
          throw new Error("Expected exactly one summary");
        }
        actions.click();
      },
    },
    {
      content: "The row opened during the stream is still open",
      trigger: `${row("live_2")} .o_llm_tool_row_details`,
      run: () => window.location.reload(),
    },
    {
      content: "After a reload the run is collapsed again",
      trigger: `${SUMMARY}[aria-expanded=false]:contains(3 tools ran)`,
      isCheck: true,
    },
  ],
});
