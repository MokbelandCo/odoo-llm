/** @odoo-module **/

import { LLMMarkdownBody } from "../markdown/markdown_body";
import { LLMToolMessage } from "../components/llm_tool_message/llm_tool_message";
import { Message } from "@mail/core/common/message";
import { Message as MessageModel } from "@mail/core/common/message_model";
import {
  computeThreadToolGrouping,
  getMessagePlainText,
  getToolCallKey,
  getToolRunSummaryParts,
  isCompactToolOnlyMessage,
} from "@llm_thread/utils/tool_grouping";
import { patch } from "@web/core/utils/patch";

/**
 * PATCH 1: Message Component Static Properties
 * Adds the LLM components to the available components registry
 */
patch(Message, {
  components: { ...Message.components, LLMMarkdownBody, LLMToolMessage },
  props: [...Message.props, "llmToolRun?", "llmExpandedToolRuns?", "holdLLMScroll?"],
});

/**
 * PATCH 2: Message Component Prototype Methods
 * Adds UI rendering logic and getters for LLM message detection and styling
 * These methods are used by the component template and rendering logic
 */
patch(Message.prototype, {
  /**
   * Check if this message is in an LLM thread
   */
  get isLLMMessage() {
    return this.props.message?.model === "llm.thread";
  },

  /**
   * Get LLM role for this message
   */
  get llmRole() {
    return this.props.message?.llm_role;
  },

  /**
   * Check if message is a tool message
   */
  get isToolMessage() {
    return this.isLLMMessage && this.llmRole === "tool";
  },

  /**
   * Assistant text, shown by LLMMarkdownBody instead of the plain body.
   */
  get isLLMAssistantText() {
    return (
      this.isLLMMessage && this.llmRole === "assistant" && Boolean(this.props.message?.body)
    );
  },

  /**
   * Check if assistant message has tool calls
   */
  get hasToolCalls() {
    return (
      this.isLLMMessage &&
      this.llmRole === "assistant" &&
      this.props.message?.body_json?.tool_calls?.length > 0
    );
  },

  /**
   * True when this message should render only compact tool row(s), without
   * avatar, sender header, standard message bubble, or message hover actions.
   */
  get isCompactToolOnlyMessage() {
    return isCompactToolOnlyMessage(this.props.message);
  },

  /**
   * Return true when an assistant message has visible text beyond tool calls.
   */
  get hasAssistantVisibleText() {
    return this.isLLMMessage && getMessagePlainText(this.props.message) !== "";
  },

  /**
   * Pair each tool call on this assistant message with its matching tool result
   * message(s) by stable tool_call_id (never by tool name).
   */
  get pairedToolRows() {
    if (!this.hasToolCalls) {
      return [];
    }
    const calls = this.props.message?.body_json?.tool_calls || [];
    const threadMessages =
      this.props.thread?.nonEmptyMessages ||
      this.props.message?.originThread?.nonEmptyMessages ||
      [];
    const grouping = computeThreadToolGrouping(threadMessages);
    const rows = calls.map((toolCall, idx) => {
      const callId = getToolCallKey(this.props.message, toolCall, idx);
      return {
        callId,
        toolCall,
        toolMessage: grouping.toolMessageByCallId.get(callId) || null,
        attempts: grouping.toolAttemptsByCallId.get(callId) || [],
      };
    });
    const rowKeys = this.props.llmToolRun?.rowKeys;
    return rowKeys ? rows.filter((row) => rowKeys.has(row.callId)) : rows;
  },

  get isLLMToolRunExpanded() {
    return Boolean(
      this.props.llmToolRun?.run.messageIds.some((id) =>
        this.props.llmExpandedToolRuns.has(id)
      )
    );
  },

  /**
   * Finished rows stay mounted while collapsed, so each row keeps its own
   * disclosure state.
   */
  get areLLMToolRowsHidden() {
    return Boolean(this.props.llmToolRun) && !this.isLLMToolRunExpanded;
  },

  get llmToolRunSummary() {
    if (!this.props.llmToolRun?.isLeader) {
      return null;
    }
    const { run } = this.props.llmToolRun;
    return {
      parts: getToolRunSummaryParts(run),
      hasFailure: Boolean(run.counts.failed),
    };
  },

  onClickLLMToolRunSummary() {
    const { messageIds } = this.props.llmToolRun.run;
    const isExpanded = this.isLLMToolRunExpanded;
    this.props.holdLLMScroll();
    for (const id of messageIds) {
      if (isExpanded) {
        this.props.llmExpandedToolRuns.delete(id);
      } else {
        this.props.llmExpandedToolRuns.add(id);
      }
    }
  },

  /**
   * Add LLM-specific CSS classes to Odoo 17's mail.Message attClass map.
   */
  get attClass() {
    const res = super.attClass;
    if (this.isLLMMessage) {
      res["o-llm-message"] = true;
      if (this.llmRole) {
        res[`o-llm-message-${this.llmRole}`] = true;
      }
      if (this.isCompactToolOnlyMessage) {
        res["o-llm-message-tool-compact"] = true;
        res["mt-2"] = false;
        res["py-1"] = false;
        const toolRun = this.props.llmToolRun;
        res["d-none"] =
          Boolean(toolRun) &&
          !toolRun.isLeader &&
          (this.areLLMToolRowsHidden || toolRun.rowKeys.size === 0);
      }
      if (this.llmRole === "assistant" && this.props.message?.isPending) {
        res["o-llm-message-streaming"] = true;
      }
    }
    return res;
  },
});

/**
 * PATCH 3: Message Model (Data Layer)
 * Odoo 17 uses an isEmpty getter (18.0 used computeIsEmpty).
 * Keep LLM tool/assistant payloads visible in the thread.
 */
patch(MessageModel.prototype, {
  get isEmpty() {
    if (this.model === "llm.thread") {
      if (
        this.llm_role === "assistant" &&
        this.body_json?.tool_calls?.length > 0
      ) {
        return false;
      }
      if (this.llm_role === "tool" && this.body_json) {
        return false;
      }
    }
    return super.isEmpty;
  },
});
