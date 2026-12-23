/** @odoo-module **/

import { Thread } from "@mail/core/common/thread";
import { reactive, useState } from "@odoo/owl";
import {
  computeSettledToolRuns,
  computeThreadToolGrouping,
  isCompactToolOnlyMessage,
} from "@llm_thread/utils/tool_grouping";
import { browser } from "@web/core/browser/browser";
import { patch } from "@web/core/utils/patch";
import { useService } from "@web/core/utils/hooks";

/**
 * Patch Thread component to handle LLM-specific message rendering and styling
 * Only affects llm.thread models, preserves all normal mail functionality
 */
patch(Thread.prototype, {
  setup() {
    super.setup();
    try {
      this._llmStore = useState(useService("llm.store"));
    } catch (_error) {
      this._llmStore = null;
    }
    // Ids of the messages whose tool run is expanded. Only messages subscribe
    // to it: re-rendering the thread would scroll it back to the bottom.
    this.llmExpandedToolRuns = reactive(new Set());
    this.holdLLMScroll = () => {
      const scrollable = this.scrollableRef.el;
      if (!scrollable) {
        return;
      }
      // A thread left at "bottom" would follow the added rows and push the
      // clicked summary out of view.
      this.props.thread.scrollTop = scrollable.scrollTop;
      // Once the rows are rendered, let the thread follow new messages again
      // if it still is at the bottom.
      browser.requestAnimationFrame(() =>
        browser.requestAnimationFrame(() => scrollable.dispatchEvent(new Event("scroll")))
      );
    };
  },

  get llmStore() {
    return this._llmStore;
  },

  /**
   * Check if current thread is an LLM thread
   */
  get isLLMThread() {
    return this.props.thread?.model === "llm.thread";
  },

  /**
   * Check if thread is currently streaming
   */
  get isStreaming() {
    if (!this.isLLMThread) return false;
    return this.llmStore?.getStreamingStatus() || false;
  },

  /**
   * Override getMessageClass to add LLM-specific styling
   * @param {Object} message - Message object
   * @returns {String} CSS class names for the message
   */
  getMessageClass(message) {
    let className = super.getMessageClass ? super.getMessageClass(message) : "";

    if (this.isLLMThread && message.llm_role) {
      className += ` o-llm-message o-llm-message-${message.llm_role}`;

      // Add streaming indicator for assistant messages
      if (message.llm_role === "assistant" && message.isPending) {
        className += " o-llm-message-streaming";
      }
    }

    return className;
  },

  /**
   * Override message rendering for LLM threads
   * @param {Object} message - Message object
   * @returns {String} Rendered message HTML
   */
  renderMessage(message) {
    if (this.isLLMThread) {
      // For LLM threads, we might want to process markdown or add special formatting
      const renderedMessage = super.renderMessage
        ? super.renderMessage(message)
        : message;

      // Add LLM-specific message processing here if needed
      // For now, just return the standard rendered message
      return renderedMessage;
    }

    // Use original rendering for non-LLM threads
    return super.renderMessage ? super.renderMessage(message) : message;
  },

  /**
   * Override scrollToBottom to handle streaming messages
   */
  scrollToBottom() {
    super.scrollToBottom?.();

    // For LLM threads, ensure we scroll when new chunks arrive
    if (this.isLLMThread && this.isStreaming) {
      // Scroll after a short delay to account for content updates
      setTimeout(() => {
        super.scrollToBottom?.();
      }, 100);
    }
  },

  /**
   * Add LLM-specific CSS classes to thread container
   */
  get className() {
    let className = super.className || "";

    if (this.isLLMThread) {
      className += " o-llm-thread";

      if (this.isStreaming) {
        className += " o-llm-thread-streaming";
      }
    }

    return className;
  },

  /**
   * Visual-only tool request/result grouping for LLM threads.
   */
  get llmToolGrouping() {
    if (!this.isLLMThread) {
      return null;
    }
    return computeThreadToolGrouping(this.props.thread?.nonEmptyMessages || []);
  },

  /**
   * Messages to render in the thread, suppressing paired tool result cards so
   * each request+result renders as one compact row with no blank placeholder.
   */
  get visibleMessages() {
    const base = this.props.thread?.nonEmptyMessages || [];
    const ordered = this.props.order === "asc" ? base : [...base].reverse();
    if (!this.isLLMThread) {
      return ordered;
    }
    const suppressed = this.llmToolGrouping?.suppressedToolMessageIds;
    if (!suppressed || suppressed.size === 0) {
      return ordered;
    }
    return ordered.filter((msg) => !suppressed.has(msg.id));
  },

  /**
   * Finished tool runs shown behind one summary row, by message id. The
   * chatter (newest first) keeps its individual rows.
   */
  get llmToolRuns() {
    if (!this.isLLMThread || this.props.order !== "asc") {
      return null;
    }
    return computeSettledToolRuns(this.props.thread.nonEmptyMessages, {
      isStreaming: Boolean(this.llmStore?.isStreamingThread(this.props.thread.id)),
    });
  },

  /**
   * Override isSquashed to prevent squashing messages with different LLM roles
   * or squashing compact tool rows with normal messages.
   * @param {Object} msg - Current message
   * @param {Object} prevMsg - Previous message
   * @returns {Boolean} Whether messages should be squashed together
   */
  isSquashed(msg, prevMsg) {
    if (this.isLLMThread && prevMsg) {
      if (isCompactToolOnlyMessage(msg) || isCompactToolOnlyMessage(prevMsg)) {
        return false;
      }
      if ((msg.llm_role || prevMsg.llm_role) && msg.llm_role !== prevMsg.llm_role) {
        return false;
      }
    }

    return super.isSquashed(msg, prevMsg);
  },
});
