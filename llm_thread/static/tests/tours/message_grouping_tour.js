/** @odoo-module **/

import { registry } from "@web/core/registry";

function assert(condition, message) {
  if (!condition) {
    throw new Error(`MH-1644 message grouping tour failed: ${message}`);
  }
}

function getVisibleMessages() {
  return Array.from(document.querySelectorAll(".o_LLMChatContainer .o-mail-Message"));
}

function findMessageByText(messages, snippet) {
  return messages.find((el) => (el.textContent || "").includes(snippet));
}

registry.category("web_tour.tours").add("llm_thread_message_grouping_tour", {
  test: true,
  steps: () => [
    {
      content: "Wait for LLM Chat container and messages to load",
      trigger: ".o_LLMChatContainer .o-mail-Message:contains('MH1644_ADMIN_1')",
      run: () => {},
    },
    {
      content: "Wait for all seeded messages including assistant reply",
      trigger: ".o_LLMChatContainer .o-mail-Message:contains('MH1644-ASSISTANT-1')",
      run: () => {
        const messages = getVisibleMessages();
        const admin1 = findMessageByText(messages, "MH1644_ADMIN_1");
        const drJohn1 = findMessageByText(messages, "MH1644_DRJOHN_1");
        const admin2 = findMessageByText(messages, "MH1644_ADMIN_2");
        const admin3 = findMessageByText(messages, "MH1644_ADMIN_3_SQUASH");
        const assistant1 = findMessageByText(messages, "MH1644-ASSISTANT-1");

        assert(admin1 && drJohn1 && admin2 && admin3 && assistant1, "Expected all 5 seeded messages");

        // Alternating authors with the same llm_role='user' must NOT be squashed
        assert(
          !admin1.classList.contains("o-squashed"),
          "First Administrator message must start a sender group"
        );
        assert(
          !drJohn1.classList.contains("o-squashed"),
          "Dr John message after Administrator (same user role) must NOT be squashed"
        );
        assert(
          (drJohn1.querySelector(".o-mail-Message-author")?.textContent || "").includes("Dr John"),
          "Dr John message must render the Dr John sender label"
        );
        assert(
          Boolean(drJohn1.querySelector(".o-mail-Message-avatar")),
          "Dr John message must render its avatar"
        );
        assert(
          !admin2.classList.contains("o-squashed"),
          "Administrator message after Dr John (same user role) must NOT be squashed"
        );
        assert(
          Boolean(admin2.querySelector(".o-mail-Message-author")),
          "Administrator message after Dr John must render the sender header"
        );

        // Consecutive messages from the same author & same role within 60s STILL squash
        assert(
          admin3.classList.contains("o-squashed"),
          "Consecutive message from same author and same user role within 60s should still squash"
        );

        // Different llm_role (assistant after user) must NOT squash
        assert(
          !assistant1.classList.contains("o-squashed"),
          "Assistant message after user message must start a new group"
        );
      },
    },
  ],
});
