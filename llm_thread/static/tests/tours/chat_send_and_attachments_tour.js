/** @odoo-module **/

import { registry } from "@web/core/registry";

/**
 * mh_web_tour replaces Odoo's tour engine: it types with `edit` instead of `text`,
 * ignores `extra_trigger` and does not click on steps without `run`.
 * The steps below work with both engines.
 */

const CHAT = ".o_LLMChatContainer";
const COMPOSER = `${CHAT} .o-mail-Composer`;
const INPUT = `${COMPOSER} .o-mail-Composer-input`;
const SEND_BTN = `${COMPOSER} .o-mail-Composer-send`;

function assert(condition, message) {
  if (!condition) {
    throw new Error(`MH-1836 tour assertion failed: ${message}`);
  }
}

function getServices() {
  const env = odoo.__WOWL_DEBUG__?.root?.env;
  assert(env?.services, "Odoo OWL root env services not available");
  return env.services;
}

function typeInComposer(inputEl, text) {
  inputEl.focus();
  if (inputEl.tagName === "TEXTAREA" || inputEl.tagName === "INPUT") {
    const setter = Object.getOwnPropertyDescriptor(
      window.HTMLTextAreaElement.prototype,
      "value"
    )?.set;
    if (setter && inputEl.tagName === "TEXTAREA") {
      setter.call(inputEl, text);
    } else {
      inputEl.value = text;
    }
    inputEl.dispatchEvent(new InputEvent("input", { bubbles: true, data: text }));
  } else {
    inputEl.textContent = text;
    inputEl.dispatchEvent(new InputEvent("input", { bubbles: true, data: text }));
  }
}

function pressEnter(inputEl) {
  inputEl.dispatchEvent(
    new KeyboardEvent("keydown", {
      key: "Enter",
      code: "Enter",
      bubbles: true,
      cancelable: true,
    })
  );
}

async function attachSyntheticFile(mailStore, thread, filename, mimeType, bytes) {
  const formData = new FormData();
  formData.append("csrf_token", odoo.csrf_token);
  formData.append("thread_id", String(thread.id));
  formData.append("thread_model", "llm.thread");
  formData.append("is_pending", "true");
  formData.append("ufile", new File([bytes], filename, { type: mimeType }));
  const resp = await fetch("/mail/attachment/upload", {
    method: "POST",
    body: formData,
    credentials: "same-origin",
  });
  assert(resp.ok, `Attachment upload failed for ${filename}: HTTP ${resp.status}`);
  const payload = await resp.json();
  assert(payload && payload.id, `Upload response missing attachment id for ${filename}`);
  const attRecord = mailStore.Attachment.insert(payload);
  assert(attRecord, `Uploaded attachment ${filename} (${payload.id}) must exist in mail.store`);
  thread.composer.attachments.push(attRecord);
  return attRecord;
}

// 1x1 transparent PNG
const SYNTHETIC_PNG = new Uint8Array([
  0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00, 0x00, 0x0d,
  0x49, 0x48, 0x44, 0x52, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
  0x08, 0x06, 0x00, 0x00, 0x00, 0x1f, 0x15, 0xc4, 0x89, 0x00, 0x00, 0x00,
  0x0a, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9c, 0x63, 0x00, 0x01, 0x00, 0x00,
  0x05, 0x00, 0x01, 0x0d, 0x0a, 0x2d, 0xb4, 0x00, 0x00, 0x00, 0x00, 0x49,
  0x45, 0x4e, 0x44, 0xae, 0x42, 0x60, 0x82,
]);

// Minimal valid PDF
const SYNTHETIC_PDF = new TextEncoder().encode(
  "%PDF-1.4\n1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n" +
    "2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n" +
    "3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>endobj\n" +
    "xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n" +
    "trailer<< /Size 4 /Root 1 0 R >>\nstartxref\n190\n%%EOF\n"
);

const SYNTHETIC_TXT = new TextEncoder().encode("MH-1836 synthetic text attachment payload\n");

registry.category("web_tour.tours").add("llm_thread_send_and_attachments_tour", {
  test: true,
  steps: () => [
    {
      content: "Wait for primary LLM thread to be active",
      trigger: `${CHAT} .o-llm-thread-active`,
      isCheck: true,
    },
    {
      content: "Verify Odoo 17 composer model and send plain text via Enter",
      trigger: INPUT,
      run() {
        const services = getServices();
        const mailStore = services["mail.store"];
        const activeThread = mailStore.discuss?.thread;
        assert(activeThread?.model === "llm.thread", "Active discuss thread must be llm.thread");
        assert(
          activeThread.composer && "textInputContent" in activeThread.composer,
          "Odoo 17 Composer model must expose textInputContent"
        );
        assert(
          Boolean(mailStore.Message),
          "Odoo 17 mail.store must expose Message model"
        );

        const input = document.querySelector(INPUT);
        typeInComposer(input, "MH1836_TEXT_ENTER");
        pressEnter(input);
      },
    },
    {
      content: "Verify user message rendered once and assistant streamed response arrived",
      trigger: `${CHAT} .o-mail-Message:contains("MH1836_TEXT_ENTER")`,
      async run() {
        const services = getServices();
        const llmStore = services["llm.store"];
        const mailStore = services["mail.store"];
        const thread = mailStore.discuss.thread;

        // Wait for streaming to complete
        const deadline = Date.now() + 8000;
        while (llmStore.isStreamingThread(thread.id) && Date.now() < deadline) {
          await new Promise((r) => setTimeout(r, 50));
        }
        assert(!llmStore.isStreamingThread(thread.id), "Stream did not finish after plain text send");

        const userMsgs = thread.messages.filter(
          (m) => m.llm_role === "user" && String(m.body || "").includes("MH1836_TEXT_ENTER")
        );
        assert(userMsgs.length === 1, `Expected exactly 1 user message, got ${userMsgs.length}`);
        const assistantMsgs = thread.messages.filter((m) => m.llm_role === "assistant");
        assert(assistantMsgs.length >= 1, "Expected at least 1 streamed assistant reply");
        assert(
          (thread.composer.textInputContent || "").trim() === "",
          "Composer text must reset after server acknowledgement"
        );
      },
    },
    {
      content: "Attach synthetic TXT file and send attachment-only message",
      trigger: INPUT,
      async run() {
        const services = getServices();
        const mailStore = services["mail.store"];
        const thread = mailStore.discuss.thread;

        await attachSyntheticFile(
          mailStore,
          thread,
          "mh1836_only.txt",
          "text/plain",
          SYNTHETIC_TXT
        );

        // Send via Send button if visible, else Enter
        const sendBtn = document.querySelector(SEND_BTN);
        if (sendBtn && !sendBtn.disabled) {
          sendBtn.click();
        } else {
          pressEnter(document.querySelector(INPUT));
        }
      },
    },
    {
      content: "Verify attachment-only message rendered with TXT attachment and composer cleared",
      trigger: `${CHAT} .o-mail-AttachmentList :contains("mh1836_only.txt")`,
      async run() {
        const services = getServices();
        const llmStore = services["llm.store"];
        const mailStore = services["mail.store"];
        const thread = mailStore.discuss.thread;

        const deadline = Date.now() + 8000;
        while (llmStore.isStreamingThread(thread.id) && Date.now() < deadline) {
          await new Promise((r) => setTimeout(r, 50));
        }
        assert(!llmStore.isStreamingThread(thread.id), "Attachment-only stream did not finish");
        assert(
          thread.composer.attachments.length === 0,
          "Composer attachments must clear after server acknowledgement"
        );
      },
    },
    {
      content: "Attach synthetic PNG image + text and send",
      trigger: INPUT,
      async run() {
        const services = getServices();
        const mailStore = services["mail.store"];
        const thread = mailStore.discuss.thread;

        await attachSyntheticFile(
          mailStore,
          thread,
          "mh1836_image.png",
          "image/png",
          SYNTHETIC_PNG
        );

        const input = document.querySelector(INPUT);
        typeInComposer(input, "MH1836_TEXT_AND_PNG");
        pressEnter(input);
      },
    },
    {
      content: "Verify text + PNG message rendered without TypeError",
      trigger: `${CHAT} .o-mail-Message:contains("MH1836_TEXT_AND_PNG")`,
      async run() {
        const services = getServices();
        const llmStore = services["llm.store"];
        const mailStore = services["mail.store"];
        const thread = mailStore.discuss.thread;

        const deadline = Date.now() + 8000;
        while (llmStore.isStreamingThread(thread.id) && Date.now() < deadline) {
          await new Promise((r) => setTimeout(r, 50));
        }
        assert(!llmStore.isStreamingThread(thread.id), "Text+PNG stream did not finish");
        const pngMsg = thread.messages.find((m) =>
          String(m.body || "").includes("MH1836_TEXT_AND_PNG")
        );
        assert(pngMsg, "Text+PNG message must be in thread.messages");
        assert(
          (pngMsg.attachments || []).some((a) => a.name === "mh1836_image.png"),
          "PNG attachment must be linked to Message in mail.store"
        );
      },
    },
    {
      content: "Attach synthetic PDF + text and send",
      trigger: INPUT,
      async run() {
        const services = getServices();
        const mailStore = services["mail.store"];
        const thread = mailStore.discuss.thread;

        await attachSyntheticFile(
          mailStore,
          thread,
          "mh1836_doc.pdf",
          "application/pdf",
          SYNTHETIC_PDF
        );

        const input = document.querySelector(INPUT);
        typeInComposer(input, "MH1836_TEXT_AND_PDF");
        pressEnter(input);
      },
    },
    {
      content: "Verify text + PDF message rendered and exercise SSE non-active thread + failure draft preservation",
      trigger: `${CHAT} .o-mail-Message:contains("MH1836_TEXT_AND_PDF")`,
      async run() {
        const services = getServices();
        const llmStore = services["llm.store"];
        const mailStore = services["mail.store"];
        const activeThread = mailStore.discuss.thread;

        const deadline = Date.now() + 8000;
        while (llmStore.isStreamingThread(activeThread.id) && Date.now() < deadline) {
          await new Promise((r) => setTimeout(r, 50));
        }
        assert(!llmStore.isStreamingThread(activeThread.id), "Text+PDF stream did not finish");

        const pdfMsg = activeThread.messages.find((m) =>
          String(m.body || "").includes("MH1836_TEXT_AND_PDF")
        );
        assert(pdfMsg, "Text+PDF message must be in thread.messages");
        assert(
          (pdfMsg.attachments || []).some((a) => a.name === "mh1836_doc.pdf"),
          "PDF attachment must be linked to Message in mail.store"
        );

        // Verify SSE message_create/message_chunk/message_update on a NON-active thread
        const otherThread = llmStore.llmThreadList.find((t) => t.id !== activeThread.id);
        assert(otherThread, "Secondary thread must exist for cross-thread SSE isolation check");
        const activeCountBefore = activeThread.messages.length;
        const syntheticMsgId = 999988;

        llmStore.handleStreamMessage(otherThread.id, {
          type: "message_create",
          message: {
            id: syntheticMsgId,
            model: "llm.thread",
            res_id: otherThread.id,
            llm_role: "assistant",
            body: "<p>Chunk 1</p>",
          },
        });
        llmStore.handleStreamMessage(otherThread.id, {
          type: "message_chunk",
          message: {
            id: syntheticMsgId,
            model: "llm.thread",
            res_id: otherThread.id,
            llm_role: "assistant",
            body: "<p>Chunk 1 + Chunk 2</p>",
          },
        });
        llmStore.handleStreamMessage(otherThread.id, {
          type: "message_update",
          message: {
            id: syntheticMsgId,
            model: "llm.thread",
            res_id: otherThread.id,
            llm_role: "assistant",
            body: "<p>Final Updated Reply</p>",
          },
        });

        assert(
          activeThread.messages.length === activeCountBefore,
          "SSE event for another thread must not insert into active thread"
        );
        const matchingInOther = otherThread.messages.filter((m) => m.id === syntheticMsgId);
        assert(
          matchingInOther.length === 1,
          `Repeated SSE create/chunk/update must not duplicate message, got ${matchingInOther.length}`
        );
        assert(
          String(matchingInOther[0].body).includes("Final Updated Reply"),
          "SSE message_update must update existing Message record in place"
        );

        // The message shows and the composer empties before the server confirms;
        // a failed send removes the message and gives the draft back.
        const originalStart = llmStore.startLLMStreaming;
        const shownCopies = () =>
          [...document.querySelectorAll(".o-mail-Message-body")].filter((el) =>
            el.innerText.includes("UNSENT_DRAFT_MUST_SURVIVE")
          ).length;
        let confirm = null;
        const confirmation = new Promise((resolve) => (confirm = resolve));
        llmStore.startLLMStreaming = async (tid) => {
          await confirmation;
          llmStore.handleStreamMessage(tid, { type: "done" });
          return { posted: false, error: "done_without_user_post" };
        };
        try {
          const input = document.querySelector(INPUT);
          typeInComposer(input, "UNSENT_DRAFT_MUST_SURVIVE");
          pressEnter(input);
          await new Promise((r) => setTimeout(r, 150));
          assert(shownCopies() === 1, "Message must show before the confirmation");
          assert(input.value === "", "Composer must be empty before the confirmation");
          typeInComposer(input, "typed meanwhile");
          confirm();
          for (let i = 0; i < 40 && shownCopies(); i++) {
            await new Promise((r) => setTimeout(r, 50));
          }
          assert(shownCopies() === 0, "A message that was not sent must disappear");
          assert(
            activeThread.composer.textInputContent ===
              "UNSENT_DRAFT_MUST_SURVIVE\ntyped meanwhile",
            `Unsent draft must be preserved on failed send, got: ${activeThread.composer.textInputContent}`
          );
        } finally {
          llmStore.startLLMStreaming = originalStart;
        }
      },
    },
  ],
});

registry.category("web_tour.tours").add("llm_thread_popup_send_and_chatter_tour", {
  test: true,
  steps: () => [
    {
      content: "Open LLM chat popup from systray",
      trigger: ".o-llm-Systray-toggler",
      run: "click",
    },
    {
      content: "Type and send a message inside the popup composer",
      trigger: ".o-llm-ChatWindow .o-mail-Composer-input",
      run() {
        const input = document.querySelector(".o-llm-ChatWindow .o-mail-Composer-input");
        assert(input, "Popup composer input not found");
        typeInComposer(input, "MH1836_POPUP_TEXT");
        pressEnter(input);
      },
    },
    {
      content: "Verify popup message appears in popup window and stream finishes",
      trigger: '.o-llm-ChatWindow .o-mail-Message:contains("MH1836_POPUP_TEXT")',
      async run() {
        const services = getServices();
        const llmStore = services["llm.store"];
        const deadline = Date.now() + 8000;
        while (llmStore.streamingThreads.size > 0 && Date.now() < deadline) {
          await new Promise((r) => setTimeout(r, 50));
        }
        assert(llmStore.streamingThreads.size === 0, "Popup stream did not finish");
      },
    },
  ],
});
