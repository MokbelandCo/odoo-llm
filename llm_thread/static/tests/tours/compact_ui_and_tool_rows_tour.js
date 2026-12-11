/** @odoo-module **/

import { registry } from "@web/core/registry";

function assert(condition, message) {
  if (!condition) {
    throw new Error(`MH-1780 compact UI & tool rows tour failed: ${message}`);
  }
}

function getLongAssistantMessage(root) {
  const messages = Array.from(root.querySelectorAll(".o-mail-Message.o-llm-message"));
  return messages.find((m) =>
    (m.textContent || "").includes('no model named "label" or "mh.label"')
  );
}

registry.category("web_tour.tours").add("llm_thread_compact_ui_and_tool_rows_tour", {
  test: true,
  steps: () => [
    {
      content: "Wait for full-screen LLM Chat container and seeded messages",
      trigger: ".o_LLMChatContainer .o-mail-Message:contains('mh.label')",
      run: () => {},
    },
    {
      content: "Verify full-screen compact tool rows, pairing by ID, and zero duplicate/orphan blanks",
      trigger: '.o_LLMChatContainer .o_llm_tool_row[data-tool-call-id="call_4c5w7EQHAosNOvnPZd1QzY7E"]',
      run: () => {
        const container = document.querySelector(".o_LLMChatContainer");
        // 1. Paired failed tool call yields exactly 1 row, collapsed, no avatar/header
        const failedRows = container.querySelectorAll(
          '.o_llm_tool_row[data-tool-call-id="call_4c5w7EQHAosNOvnPZd1QzY7E"]'
        );
        assert(failedRows.length === 1, `Expected 1 failed paired row, got ${failedRows.length}`);
        const failedMsg = failedRows[0].closest(".o-mail-Message");
        assert(
          failedMsg.classList.contains("o-llm-message-tool-compact"),
          "Tool-only assistant message should have o-llm-message-tool-compact class"
        );
        assert(
          !failedMsg.querySelector(".o-mail-Message-avatar"),
          "Compact tool row must not render an avatar"
        );
        assert(
          !failedMsg.querySelector(".o-mail-Message-header"),
          "Compact tool row must not render a sender header/timestamp"
        );
        assert(
          failedRows[0].textContent.includes("odoo_record_retriever") &&
            failedRows[0].textContent.includes("Failed"),
          `Unexpected compact summary text: ${failedRows[0].textContent}`
        );
        assert(
          !failedRows[0].querySelector(".o_llm_tool_row_details"),
          "Tool row must be collapsed by default"
        );

        // 2. Two same-name parallel calls matched strictly by ID, alongside visible assistant text
        const parallelOk = container.querySelectorAll(
          '.o_llm_tool_row[data-tool-call-id="call_parallel_ok"]'
        );
        const parallelErr = container.querySelectorAll(
          '.o_llm_tool_row[data-tool-call-id="call_parallel_err"]'
        );
        assert(parallelOk.length === 1, "Expected 1 row for call_parallel_ok");
        assert(parallelErr.length === 1, "Expected 1 row for call_parallel_err");
        assert(
          parallelOk[0].textContent.includes("Completed"),
          "call_parallel_ok should show Completed"
        );
        assert(
          parallelErr[0].textContent.includes("Failed"),
          "call_parallel_err should show Failed"
        );
        const hybridMsg = parallelOk[0].closest(".o-mail-Message");
        assert(
          hybridMsg.textContent.includes("Checking partner records"),
          "Assistant text next to tool calls must remain visible"
        );
        assert(
          Boolean(hybridMsg.querySelector(".o-mail-Message-avatar")),
          "Hybrid assistant message with text should keep its avatar"
        );

        // 3. Orphan tool result renders as compact row without avatar/header
        const orphanRows = container.querySelectorAll(
          '.o_llm_tool_row[data-tool-call-id="call_orphan_1"]'
        );
        assert(orphanRows.length === 1, "Orphan tool message should render once");
        assert(
          !orphanRows[0].closest(".o-mail-Message").querySelector(".o-mail-Message-avatar"),
          "Orphan tool row must not render an avatar"
        );

        // 4. Total tool rows = 5 (no duplicates, no suppressed paired tool cards)
        const allToolRows = container.querySelectorAll(".o_llm_tool_row");
        assert(allToolRows.length === 5, `Expected 5 total tool rows, got ${allToolRows.length}`);
      },
    },
    {
      content: "Expand failed tool row, verify details, and preserve expanded state across live update",
      trigger:
        '.o_LLMChatContainer .o_llm_tool_row[data-tool-call-id="call_4c5w7EQHAosNOvnPZd1QzY7E"] .o_llm_tool_row_toggle',
      run: "click",
    },
    {
      content: "Verify expanded details show ID, arguments, and error, then collapse again",
      trigger:
        '.o_LLMChatContainer .o_llm_tool_row[data-tool-call-id="call_4c5w7EQHAosNOvnPZd1QzY7E"] .o_llm_tool_row_details',
      run: () => {
        const row = document.querySelector(
          '.o_LLMChatContainer .o_llm_tool_row[data-tool-call-id="call_4c5w7EQHAosNOvnPZd1QzY7E"]'
        );
        const details = row.querySelector(".o_llm_tool_row_details");
        assert(details.textContent.includes("call_4c5w7EQHAosNOvnPZd1QzY7E"), "Missing call ID");
        assert(details.textContent.includes("mh.label"), "Missing arguments");
        assert(
          details.textContent.includes("does not exist in registry"),
          "Missing error message"
        );
        // Collapse again
        row.querySelector(".o_llm_tool_row_toggle").click();
      },
    },
    {
      content: "Open floating chat popup (380px width) to test overlay actions and narrow tool rows",
      trigger: 'button.o-llm-open-in-popup-btn[aria-label="Open in popup"]',
      run: "click",
    },
    {
      content: "Verify overlay actions do not change message body width or cause horizontal overflow in 380px popup",
      trigger: ".o-llm-ChatWindow .o-mail-Message:contains('mh.label')",
      run: () => {
        const popup = document.querySelector(".o-llm-ChatWindow");
        const msg = getLongAssistantMessage(popup);
        assert(msg, "Long assistant message not found in popup");
        const body = msg.querySelector(".o-mail-Message-body");
        const actions = msg.querySelector(".o-mail-Message-actions");
        assert(body && actions, "Message body or actions missing in popup");

        const hiddenRect = body.getBoundingClientRect();
        const actionsStyle = window.getComputedStyle(actions);
        assert(
          actionsStyle.position === "absolute",
          `Expected overlay position:absolute, got ${actionsStyle.position}`
        );

        // Make actions visible (hover/active) and re-measure body width & height
        actions.classList.remove("invisible");
        const visibleRect = body.getBoundingClientRect();
        assert(
          Math.abs(visibleRect.width - hiddenRect.width) < 0.5,
          `Message body width changed when actions appeared: ${hiddenRect.width} -> ${visibleRect.width}`
        );
        assert(
          Math.abs(visibleRect.height - hiddenRect.height) < 0.5,
          `Message body height/line-wrap changed when actions appeared: ${hiddenRect.height} -> ${visibleRect.height}`
        );
        // Full-width check: body should use most of the 380px popup beside the avatar (>250px)
        assert(
          hiddenRect.width > 250,
          `Expected full-width message body (>250px in 380px popup), got ${hiddenRect.width}px`
        );

        // Check no horizontal scrollbar on thread area
        const threadArea = popup.querySelector(".o-llm-thread-area");
        assert(
          threadArea.scrollWidth <= threadArea.clientWidth + 2,
          `Unexpected horizontal overflow in popup: scrollWidth=${threadArea.scrollWidth} > clientWidth=${threadArea.clientWidth}`
        );

        // Pending approval buttons must be visible and unclipped while collapsed on 380px popup
        const pendingRow = popup.querySelector(
          '.o_llm_tool_row[data-tool-call-id="call_pending_approval_1"]'
        );
        assert(pendingRow, "Pending approval row missing in popup");
        assert(
          !pendingRow.querySelector(".o_llm_tool_row_details"),
          "Pending approval row should be collapsed by default"
        );
        const approveBtn = pendingRow.querySelector(".o_llm_tool_approve_btn");
        const denyBtn = pendingRow.querySelector(".o_llm_tool_deny_btn");
        assert(approveBtn && denyBtn, "Approve and Deny buttons must be visible while collapsed");
        const popupRect = popup.getBoundingClientRect();
        const denyRect = denyBtn.getBoundingClientRect();
        assert(
          denyRect.width > 0 && denyRect.right <= popupRect.right + 1,
          `Deny button clipped or hidden in 380px popup: right=${denyRect.right}, popupRight=${popupRect.right}`
        );
        const toggleBtn = pendingRow.querySelector(".o_llm_tool_row_toggle");
        assert(
          (toggleBtn.getAttribute("title") || "").includes(
            "extremely_long_tool_name_for_patient_record_updater_verification"
          ),
          "Truncated long tool name must keep full accessible title"
        );
      },
    },
    {
      content: "Verify resolving pending approval status removes stale Approve/Deny buttons",
      trigger:
        '.o-llm-ChatWindow .o_llm_tool_row[data-tool-call-id="call_pending_approval_1"] .o_llm_tool_approve_btn',
      run: () => {
        const llmStore = odoo.__WOWL_DEBUG__.root.env.services["llm.store"];
        const mailStore = odoo.__WOWL_DEBUG__.root.env.services["mail.store"];
        const thread = llmStore.activeLLMThread;
        const pendingMsg = thread.messages.find(
          (m) => m.body_json?.tool_call_id === "call_pending_approval_1"
        );
        assert(pendingMsg, "Pending approval message not found in mailStore");
        // Simulate server status update to completed
        pendingMsg.body_json = {
          ...pendingMsg.body_json,
          status: "completed",
          result: { updated: true },
        };
        // Also simulate live auto-rename title update
        llmStore.handleTitleUpdate({
          thread_id: thread.id,
          name: "Label Model Inquiry",
        });
      },
    },
    {
      content: "Confirm stale Approve/Deny buttons are gone and live title updated in popup header & sidebar",
      trigger: ".o-llm-ChatWindow-header:contains('Label Model Inquiry')",
      run: () => {
        const popup = document.querySelector(".o-llm-ChatWindow");
        const resolvedRow = popup.querySelector(
          '.o_llm_tool_row[data-tool-call-id="call_pending_approval_1"]'
        );
        assert(
          !resolvedRow.querySelector(".o_llm_tool_approve_btn"),
          "Stale Approve button must disappear after resolution"
        );
        assert(
          resolvedRow.textContent.includes("Completed"),
          "Resolved row should show Completed status"
        );
        const sidebarItem = document.querySelector(
          '.o-llm-thread-item[title="Label Model Inquiry"]'
        );
        assert(sidebarItem, "Sidebar conversation list did not update live");
      },
    },
  ],
});
