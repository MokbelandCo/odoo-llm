/** @odoo-module **/

import { registry } from "@web/core/registry";

function assert(condition, message) {
  if (!condition) {
    throw new Error(`MH-1645/MH-1647 popup & title sync tour failed: ${message}`);
  }
}

/**
 * mh_web_tour replaces Odoo's tour engine: it types with `edit` instead of `text`,
 * ignores `extra_trigger` and does not click on steps without `run`.
 * The steps below work with both engines.
 */
function typeText(text) {
  return (helpers) => (helpers.edit ? helpers.edit(text) : helpers.text(text));
}

registry.category("web_tour.tours").add("llm_thread_popup_and_title_sync_tour", {
  test: true,
  steps: () => [
    {
      content: "Wait for full-screen LLM Chat container and seeded message",
      trigger: ".o_LLMChatContainer .o-mail-Message:contains('MH1645_HISTORY_MSG')",
      run: () => {},
    },
    {
      content: "Verify Open in popup button exists with accessible label and tooltip, then click it",
      trigger:
        'button.o-llm-open-in-popup-btn[aria-label="Open in popup"][title="Open in popup"]',
      run: "click",
    },
    {
      content: "Verify popup opens with the same thread title and history",
      trigger: ".o-llm-ChatWindow .o-mail-Message:contains('MH1645_HISTORY_MSG')",
      run: () => {
        const popups = document.querySelectorAll(".o-llm-ChatWindow");
        assert(popups.length === 1, `Expected 1 popup window, found ${popups.length}`);
        assert(
          popups[0].classList.contains("o-focused"),
          "Opened popup should be focused"
        );
      },
    },
    {
      content: "Click Open in popup a second time to verify focus without duplication",
      trigger:
        'button.o-llm-open-in-popup-btn[aria-label="Open in popup"][title="Open in popup"]',
      run: "click",
    },
    {
      content: "Verify still only 1 popup exists and maximize it back to full-screen",
      trigger: ".o-llm-ChatWindow .o-llm-ChatWindow-maximize",
      run: () => {
        const popups = document.querySelectorAll(".o-llm-ChatWindow");
        assert(popups.length === 1, `Expected 1 popup after second click, found ${popups.length}`);
        document.querySelector(".o-llm-ChatWindow .o-llm-ChatWindow-maximize").click();
      },
    },
    {
      content: "Verify full-screen still displays the same thread and history after maximizing",
      trigger: ".o_LLMChatContainer .o-mail-Message:contains('MH1645_HISTORY_MSG')",
      run: () => {
        const popups = document.querySelectorAll(".o-llm-ChatWindow");
        assert(popups.length === 0, "Popup should close when maximized to full-screen");
      },
    },
    {
      content: "Type unsent draft text into full-screen composer",
      trigger: ".o_LLMChatContainer .o-mail-Composer-input",
      run: typeText("Unsent draft text preserved"),
    },
    {
      content: "Re-open popup so both full-screen and popup show the same thread simultaneously",
      trigger:
        'button.o-llm-open-in-popup-btn[aria-label="Open in popup"][title="Open in popup"]',
      run: "click",
    },
    {
      content: "Verify popup opened and simulate live title update event from a second client",
      trigger: ".o-llm-ChatWindow .o-mail-Message:contains('MH1645_HISTORY_MSG')",
      run: () => {
        const llmStore = odoo.__WOWL_DEBUG__.root.env.services["llm.store"];
        const activeThread = llmStore.activeLLMThread;
        assert(activeThread, "Active LLM thread missing in llm.store");
        const updated = llmStore.handleTitleUpdate({
          thread_id: activeThread.id,
          name: "Live Renamed Conversation",
        });
        assert(updated, "handleTitleUpdate should return true for loaded thread");
      },
    },
    {
      content: "Verify full-screen header, sidebar, and popup header all show the new title live",
      trigger: ".o-llm-ChatWindow-header:contains('Live Renamed Conversation')",
      run: () => {
        const fullHeader = document.querySelector(".o_LLMChatContainer .o-llm-thread-header h5");
        assert(
          fullHeader && fullHeader.textContent.includes("Live Renamed Conversation"),
          "Full-screen header did not update live"
        );
        const sidebarItem = document.querySelector(
          '.o-llm-thread-item[title="Live Renamed Conversation"]'
        );
        assert(sidebarItem, "Sidebar item did not update live");
        const popupHeader = document.querySelector(".o-llm-ChatWindow-header");
        assert(
          popupHeader && popupHeader.textContent.includes("Live Renamed Conversation"),
          "Popup header did not update live"
        );
        const composerInput = document.querySelector(".o_LLMChatContainer .o-mail-Composer-input");
        assert(
          composerInput && composerInput.value.includes("Unsent draft text preserved"),
          "Unsent composer draft was lost on live title update"
        );
      },
    },
  ],
});
