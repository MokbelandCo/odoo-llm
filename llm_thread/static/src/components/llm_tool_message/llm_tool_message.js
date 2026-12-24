/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";
import { Component, useState } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";

const PENDING_APPROVAL_STATUSES = [
  "awaiting_approval",
  "pending_approval",
  "approval_required",
];
const DENIED_STATUSES = ["declined", "denied", "rejected", "cancelled"];

/**
 * Compact single-line disclosure component for LLM tool requests and results.
 * Defaults to collapsed; preserves expanded state across asynchronous updates;
 * keeps Approve/Deny controls visible while approval is pending.
 */
export class LLMToolMessage extends Component {
  static template = "llm_thread.LLMToolMessage";
  static props = {
    message: { type: Object },
    toolCall: { type: Object, optional: true },
    attempts: { type: Array, optional: true },
  };

  setup() {
    this.orm = useService("orm");
    try {
      this.mailStore = useService("mail.store");
    } catch (_error) {
      this.mailStore = null;
    }
    this.state = useState({
      expanded: false,
      approvalBusy: false,
      approvalError: "",
    });
  }

  /**
   * True when props.message is the paired tool execution/result message.
   */
  get hasToolResultMessage() {
    return this.props.message?.llm_role === "tool" && Boolean(this.props.message?.body_json);
  }

  /**
   * Get tool data from paired tool message body_json (empty dict when still pending request).
   */
  get toolData() {
    if (this.hasToolResultMessage) {
      return this.props.message.body_json || {};
    }
    return {};
  }

  /**
   * Get tool name from result payload or paired request tool_call.
   */
  get toolName() {
    return (
      this.toolData.tool_name ||
      this.props.toolCall?.function?.name ||
      _t("Unknown Tool")
    );
  }

  /**
   * Get stable tool call ID from result payload or paired request tool_call.
   */
  get toolCallId() {
    return this.toolData.tool_call_id || this.props.toolCall?.id || "N/A";
  }

  /**
   * Get raw tool status.
   */
  get status() {
    if (this.toolData.status) {
      return this.toolData.status;
    }
    if (this.props.toolCall) {
      return "requested";
    }
    return "unknown";
  }

  /**
   * Base statusLabel hook (extended by mh_llm_client_tools / mh_llm_live_voice).
   */
  get statusLabel() {
    return this.status;
  }

  /**
   * Concise human-readable status shown in the single-line summary row.
   */
  get compactStatusLabel() {
    const customLabel = this.statusLabel;
    if (customLabel && customLabel !== this.status) {
      return customLabel;
    }
    switch (this.status) {
      case "completed":
        return _t("Completed");
      case "error":
      case "failed":
        return _t("Failed");
      case "executing":
      case "running":
        return _t("Running");
      case "requested":
      case "pending":
        return _t("Pending");
      case "awaiting_approval":
      case "pending_approval":
      case "approval_required":
        return _t("Approval required");
      case "declined":
      case "denied":
      case "rejected":
        return _t("Denied");
      case "cancelled":
      case "canceled":
        return _t("Cancelled");
      case "blocked":
      case "policy_blocked":
        return _t("Blocked");
      case "expired":
      case "timeout":
      case "timed_out":
        return _t("Expired");
      case "unavailable":
        return _t("Unavailable");
      case "mcp_auth_pending":
        return _t("Auth required");
      case "mcp_install_pending":
        return _t("Install required");
      default:
        return this.status;
    }
  }

  get isSuccess() {
    return this.status === "completed";
  }

  get isError() {
    return this.status === "error" || this.status === "failed";
  }

  get isRunning() {
    return this.status === "executing" || this.status === "running";
  }

  get isDenied() {
    return DENIED_STATUSES.includes(this.status);
  }

  get isPendingApproval() {
    return PENDING_APPROVAL_STATUSES.includes(this.status);
  }

  get approvalId() {
    return (
      this.toolData.approval_id ||
      this.toolData.result?.approval_id ||
      null
    );
  }

  get canApproveOrDeny() {
    return this.isPendingApproval && Boolean(this.approvalId);
  }

  get statusTextClass() {
    if (this.isError) {
      return "o_llm_tool_row_status--error";
    }
    if (this.isPendingApproval) {
      return "o_llm_tool_row_status--pending";
    }
    if (this.isDenied) {
      return "o_llm_tool_row_status--denied";
    }
    if (this.isRunning) {
      return "o_llm_tool_row_status--running";
    }
    return "";
  }

  get statusIconClass() {
    if (this.isSuccess) {
      return "fa-check-circle text-success";
    } else if (this.isError) {
      return "fa-exclamation-circle text-danger";
    } else if (this.isRunning) {
      return "fa-spinner fa-spin text-info";
    } else if (this.isPendingApproval) {
      return "fa-shield text-warning";
    }
    return "fa-clock text-muted";
  }

  get toggleTitle() {
    return `${this.toolName} · ${this.compactStatusLabel}`;
  }

  get approveLabel() {
    return _t("Approve");
  }

  get denyLabel() {
    return _t("Deny");
  }

  get approveAriaLabel() {
    return _t("Approve %s", this.toolName);
  }

  get denyAriaLabel() {
    return _t("Deny %s", this.toolName);
  }

  /**
   * Get tool arguments as formatted JSON.
   */
  get argumentsFormatted() {
    let args = this.toolData.arguments;
    if (args === undefined && this.props.toolCall?.function?.arguments !== undefined) {
      const raw = this.props.toolCall.function.arguments;
      if (typeof raw === "string") {
        try {
          args = JSON.parse(raw);
        } catch (_err) {
          return raw;
        }
      } else {
        args = raw;
      }
    }
    if (typeof args === "string") {
      return args;
    }
    return JSON.stringify(args || {}, null, 2);
  }

  /**
   * Get tool result or error as formatted text.
   */
  get hasResultContent() {
    if (this.isError) {
      return Boolean(this.toolData.error);
    }
    return this.toolData.result !== undefined && this.toolData.result !== null;
  }

  get resultFormatted() {
    if (this.isError) {
      return this.toolData.error || _t("Unknown error");
    }
    if (!this.hasResultContent) {
      return _t("Waiting for result…");
    }
    const result = this.toolData.result;
    if (typeof result === "string") {
      return result;
    }
    return JSON.stringify(result, null, 2);
  }

  /**
   * Relevant timing/metadata shown only when expanded.
   */
  get timingText() {
    const durationMs = this.toolData.duration_ms;
    const parts = [];
    if (typeof durationMs === "number" && Number.isFinite(durationMs)) {
      parts.push(durationMs >= 1000 ? `${(durationMs / 1000).toFixed(2)}s` : `${Math.round(durationMs)}ms`);
    }
    const dt = this.props.message?.datetimeShort || this.props.message?.date;
    if (dt) {
      parts.push(String(dt));
    }
    return parts.join(" · ");
  }

  get attemptCount() {
    return this.props.attempts?.length || 1;
  }

  /**
   * Record links registered and access-checked by the server for this tool
   * result. Clicks are handled by the mail store (store_service_patch.js).
   */
  get recordLinks() {
    if (!this.hasToolResultMessage) {
      return [];
    }
    return this.props.message.llm_record_links || [];
  }

  recordLinkLabel(link) {
    return _t("Open %s", link.label);
  }

  toggleExpanded() {
    this.state.expanded = !this.state.expanded;
  }

  async _refreshToolMessage() {
    const msg = this.props.message;
    if (!msg?.id || !this.hasToolResultMessage) {
      return;
    }
    try {
      const [record] = await this.orm.read("mail.message", [msg.id], ["body_json"]);
      if (record && record.body_json) {
        msg.body_json = record.body_json;
      }
    } catch (_error) {
      // Non-fatal: live bus/stream updates will still deliver state changes
    }
  }

  async onClickApprove() {
    if (!this.canApproveOrDeny || this.state.approvalBusy) {
      return;
    }
    this.state.approvalBusy = true;
    this.state.approvalError = "";
    try {
      await this.orm.call("llm.tool.approval", "action_approve", [[this.approvalId]]);
      await this._refreshToolMessage();
    } catch (error) {
      this.state.approvalError =
        error?.data?.message || error?.message || _t("Could not approve this tool call.");
    } finally {
      this.state.approvalBusy = false;
    }
  }

  async onClickDeny() {
    if (!this.canApproveOrDeny || this.state.approvalBusy) {
      return;
    }
    this.state.approvalBusy = true;
    this.state.approvalError = "";
    try {
      await this.orm.call("llm.tool.approval", "action_decline", [[this.approvalId]]);
      await this._refreshToolMessage();
    } catch (error) {
      this.state.approvalError =
        error?.data?.message || error?.message || _t("Could not deny this tool call.");
    } finally {
      this.state.approvalBusy = false;
    }
  }
}
