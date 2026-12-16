/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";
import { Composer } from "@mail/core/common/composer";
import { registerComposerAction } from "@mail/core/common/composer_actions";
import { patch } from "@web/core/utils/patch";
import { useService } from "@web/core/utils/hooks";
import { onWillStart, onWillUpdateProps, useState } from "@odoo/owl";
import { LLMVoiceComposer } from "@llm_thread/components/llm_voice_composer/llm_voice_composer";

/**
 * Patch Composer to handle LLM threads
 * IMPORTANT: Only affects behavior when dealing with llm.thread model
 * All other mail functionality remains unchanged
 */
patch(Composer.prototype, {
  setup() {
    super.setup();

    // Initialize LLM store in setup - wrap with useState for reactivity (like Odoo does)
    try {
      this.llmStore = useState(useService("llm.store"));
    } catch (error) {
      // LLM service might not be available, that's ok
      console.warn("LLM store service not available:", error.message);
      this.llmStore = null;
    }

    this.llmMediaCapabilities = useState({
      image: false,
      pdf: false,
      text_file: true,
      direct_audio_chat: false,
      realtime_voice: false,
      batch_stt: false,
      chat_endpoint: null,
    });
    this.llmVoiceState = useState({
      busy: false,
      sending: false,
    });
    this.llmVoiceControl = {
      resetAfterSend: null,
    };

    const loadCaps = async (threadId) => {
      if (!this.llmStore || !threadId) {
        return;
      }
      try {
        const caps = await this.llmStore.getThreadMediaCapabilities(threadId);
        Object.assign(this.llmMediaCapabilities, caps || {});
      } catch (error) {
        console.warn("Could not load LLM media capabilities:", error?.message || error);
      }
    };

    onWillStart(() => {
      if (this.isLLMThread) {
        return loadCaps(this.props.composer?.thread?.id);
      }
    });
    onWillUpdateProps((nextProps) => {
      const nextId = nextProps.composer?.thread?.id;
      const nextIsLLM = nextProps.composer?.thread?.model === "llm.thread";
      if (nextIsLLM && nextId && nextId !== this.props.composer?.thread?.id) {
        return loadCaps(nextId);
      }
    });
  },

  /**
   * Check if current thread is an LLM thread
   * This is our safety check to ensure we only modify LLM-related behavior
   */
  get isLLMThread() {
    return this.props.composer?.thread?.model === "llm.thread";
  },

  /**
   * Check if this LLM thread is currently streaming
   */
  get isStreaming() {
    // Normal mail threads are never "streaming"
    if (!this.isLLMThread || !this.llmStore) {
      return false;
    }
    return this.llmStore.getStreamingStatus() || false;
  },

  get showStop() {
    if (this.isLLMThread) {
      return this.isStreaming;
    }

    return false;
  },

  getLLMSendOptions() {
    return {};
  },

  async sendMessage() {
    if (this.isLLMThread && this.llmStore) {
      if (this.isStreaming || this.llmVoiceState.busy || this.llmVoiceState.sending) {
        return;
      }
      const rawText = this.props.composer.composerText || "";
      const content = rawText.trim();
      const attachments = [...(this.props.composer.attachments || [])];
      const attachmentIds = attachments.map((att) => att.id);

      if (!content && attachmentIds.length === 0) {
        return;
      }

      const threadId = this.props.composer.thread.id;
      const sendOptions = this.getLLMSendOptions();
      this.llmVoiceState.sending = true;
      try {
        const result = await this.llmStore.sendLLMMessage(
          threadId,
          content,
          attachmentIds,
          sendOptions
        );
        if (!result?.posted) {
          return;
        }
        // Only clear sent draft items after server acknowledgement of the user message.
        if (this.props.composer?.thread?.id === threadId) {
          if ((this.props.composer.composerText || "") === rawText) {
            this.props.composer.composerText = "";
          }
          if (this.props.composer.attachments && attachmentIds.length > 0) {
            const sentSet = new Set(attachmentIds);
            for (let i = this.props.composer.attachments.length - 1; i >= 0; i--) {
              if (sentSet.has(this.props.composer.attachments[i]?.id)) {
                this.props.composer.attachments.splice(i, 1);
              }
            }
          }
          this.llmVoiceControl.resetAfterSend?.(attachmentIds);
        }
      } finally {
        this.llmVoiceState.sending = false;
      }
      return;
    }

    return super.sendMessage();
  },

  /**
   * Override onKeydown to handle LLM-specific shortcuts
   * @param {KeyboardEvent} ev - Keyboard event
   */
  onKeydown(ev) {
    // LLM-specific handling
    if (this.isLLMThread) {
      switch (ev.key) {
        case "Enter":
          // For LLM threads, always send on Enter (no Shift+Enter for newline)
          if (!ev.shiftKey && !this.isStreaming && !this.llmVoiceState.busy && !this.llmVoiceState.sending) {
            ev.preventDefault();
            this.sendMessage();
            return;
          }
          if (!ev.shiftKey && (this.llmVoiceState.busy || this.llmVoiceState.sending)) {
            ev.preventDefault();
            return;
          }
          break;
        case "Escape":
          // Stop streaming if ESC is pressed
          if (this.isStreaming) {
            ev.preventDefault();
            this.stopStreaming();
            return;
          }
          break;
      }
    }

    // For all other cases (including non-LLM threads), use original behavior
    super.onKeydown(ev);
  },

  /**
   * Stop LLM streaming (only relevant for LLM threads)
   */
  stopStreaming() {
    if (this.isLLMThread && this.llmStore) {
      const threadId = this.props.composer.thread.id;
      this.llmStore.stopStreaming(threadId);
    }
  },

  /**
   * Override placeholder for LLM threads
   */
  get placeholder() {
    if (this.isLLMThread) {
      return this.isStreaming
        ? _t("AI is responding...")
        : _t("Ask anything...");
    }

    // Use original placeholder for regular mail
    return super.placeholder || _t("Write a message...");
  },

  /**
   * Disable send while streaming (LLM only).
   * Attachment-only sends are allowed when the model accepts media.
   */
  get showComposerAvatar() {
    if (this.isLLMThread) {
      return false;
    }
    return super.showComposerAvatar;
  },

  get isSendButtonDisabled() {
    if (this.isLLMThread) {
      const hasText = Boolean(this.props.composer.composerText?.trim());
      const hasAttachments = (this.props.composer.attachments || []).length > 0;
      return (
        this.isStreaming ||
        this.llmVoiceState.busy ||
        this.llmVoiceState.sending ||
        (!hasText && !hasAttachments)
      );
    }
    return super.isSendButtonDisabled;
  },
});

Composer.components = {
  ...Composer.components,
  LLMVoiceComposer,
};

registerComposerAction("llm-stop-generation", {
  btnClass: "text-danger",
  condition: ({ owner }) => owner.showStop,
  icon: "fa fa-stop",
  name: _t("Stop generation"),
  onSelected: ({ owner }) => owner.stopStreaming(),
  sequenceQuick: 25,
});
