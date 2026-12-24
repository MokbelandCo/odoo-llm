/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";

/**
 * Pure visual-only grouping helpers for LLM tool request/result messages.
 * Never mutates persisted mail.message records or store arrays.
 */

/**
 * Extract trimmed plain text from a message HTML/text body.
 * @param {Object} message
 * @returns {string}
 */
export function getMessagePlainText(message) {
  const raw = message?.body;
  if (!raw) {
    return "";
  }
  const str = String(raw);
  if (!str.includes("<")) {
    return str.trim();
  }
  const doc = new DOMParser().parseFromString(str, "text/html");
  return (doc.body?.textContent || "").replace(/\u00a0/g, " ").trim();
}

/**
 * Return true when an assistant message has tool calls and no visible text/attachments.
 * @param {Object} message
 * @returns {boolean}
 */
export function isToolOnlyAssistantMessage(message) {
  if (!message || message.model !== "llm.thread" || message.llm_role !== "assistant") {
    return false;
  }
  const calls = message.body_json?.tool_calls;
  if (!Array.isArray(calls) || calls.length === 0) {
    return false;
  }
  if (message.attachments?.length > 0 || message.linkPreviews?.length > 0) {
    return false;
  }
  return getMessagePlainText(message) === "";
}

/**
 * Return true when a message should render as a compact tool-only row without
 * avatar, sender header, or standard message bubble/actions.
 * @param {Object} message
 * @returns {boolean}
 */
export function isCompactToolOnlyMessage(message) {
  if (!message || message.model !== "llm.thread") {
    return false;
  }
  if (message.llm_role === "tool") {
    return true;
  }
  return isToolOnlyAssistantMessage(message);
}

/**
 * Correlate assistant tool requests with tool execution/result messages by
 * stable tool_call_id (never by tool name).
 *
 * Paired tool messages are suppressed from standalone rendering so each
 * request+result pair renders as one compact row with no blank placeholder.
 * Orphan tool messages remain visible as compact rows.
 *
 * @param {Array<Object>} messages Chronological list of thread messages
 * @returns {{
 *   toolMessageByCallId: Map<string, Object>,
 *   toolAttemptsByCallId: Map<string, Array<Object>>,
 *   suppressedToolMessageIds: Set<number>,
 *   requestedCallIds: Set<string>,
 * }}
 */
export function computeThreadToolGrouping(messages) {
  const toolMessageByCallId = new Map();
  const toolAttemptsByCallId = new Map();
  const suppressedToolMessageIds = new Set();
  const requestedCallIds = new Set();

  if (!Array.isArray(messages) || messages.length === 0) {
    return {
      toolMessageByCallId,
      toolAttemptsByCallId,
      suppressedToolMessageIds,
      requestedCallIds,
    };
  }

  // Pass 1: index all tool messages by tool_call_id (latest wins as primary)
  for (const msg of messages) {
    if (!msg || msg.model !== "llm.thread" || msg.llm_role !== "tool") {
      continue;
    }
    const callId = msg.body_json?.tool_call_id;
    if (!callId) {
      continue;
    }
    const key = String(callId);
    if (!toolAttemptsByCallId.has(key)) {
      toolAttemptsByCallId.set(key, []);
    }
    toolAttemptsByCallId.get(key).push(msg);
    toolMessageByCallId.set(key, msg);
  }

  // Pass 2: mark tool messages that pair with an assistant tool_call request
  for (const msg of messages) {
    if (!msg || msg.model !== "llm.thread" || msg.llm_role !== "assistant") {
      continue;
    }
    const calls = msg.body_json?.tool_calls;
    if (!Array.isArray(calls) || calls.length === 0) {
      continue;
    }
    for (const tc of calls) {
      if (!tc || !tc.id) {
        continue;
      }
      const key = String(tc.id);
      requestedCallIds.add(key);
      const attempts = toolAttemptsByCallId.get(key);
      if (attempts) {
        for (const toolMsg of attempts) {
          suppressedToolMessageIds.add(toolMsg.id);
        }
      }
    }
  }

  // Pass 3: for orphan tool messages with duplicate callIds (retries), show only latest
  for (const [key, attempts] of toolAttemptsByCallId.entries()) {
    if (requestedCallIds.has(key) || attempts.length <= 1) {
      continue;
    }
    for (let i = 0; i < attempts.length - 1; i++) {
      suppressedToolMessageIds.add(attempts[i].id);
    }
  }

  return {
    toolMessageByCallId,
    toolAttemptsByCallId,
    suppressedToolMessageIds,
    requestedCallIds,
  };
}

/** Body posted by the server before the first chunk of an answer arrives. */
const STREAM_PLACEHOLDER = "Thinking...";

const OUTCOME_BY_STATUS = {
  completed: "success",
  error: "failed",
  failed: "failed",
  declined: "denied",
  denied: "denied",
  rejected: "denied",
  cancelled: "cancelled",
  canceled: "cancelled",
  blocked: "blocked",
  policy_blocked: "blocked",
  expired: "expired",
  timeout: "expired",
  timed_out: "expired",
  unavailable: "unavailable",
};

/** Outcomes of calls that never ran: they are "calls", not tools that "ran". */
const NOT_RUN_OUTCOMES = ["denied", "cancelled", "blocked", "expired", "unavailable"];

/**
 * Terminal outcome of a tool call. Other modules patch `getOutcome` when their
 * row label is more precise than the raw status, so counts match the rows.
 */
export const toolOutcomes = {
  /**
   * @param {Object|null} toolMessage tool result message of the call
   * @returns {string|null} null while the call may still change or needs the
   *   user. An unknown status is never assumed to be finished.
   */
  getOutcome(toolMessage) {
    if (!toolMessage) {
      return null;
    }
    const status = toolMessage.body_json?.status;
    if (!status) {
      return "other";
    }
    return OUTCOME_BY_STATUS[status] || null;
  },

  /**
   * Whether the finished row is part of the conversation (e.g. a question and
   * its answer) and must not be collapsed.
   * @param {Object|null} _toolMessage
   * @returns {boolean}
   */
  staysVisible(_toolMessage) {
    return false;
  },
};

/** Row key of the tool call at `index` of an assistant message. */
export function getToolCallKey(message, toolCall, index) {
  return toolCall?.id ? String(toolCall.id) : `call_${message.id}_${index}`;
}

function getToolRowKeys(message) {
  if (message?.model !== "llm.thread") {
    return [];
  }
  if (message.llm_role === "tool") {
    return [String(message.body_json?.tool_call_id || `message_${message.id}`)];
  }
  if (message.llm_role === "assistant" && Array.isArray(message.body_json?.tool_calls)) {
    return message.body_json.tool_calls.map((call, index) =>
      getToolCallKey(message, call, index)
    );
  }
  return [];
}

function isConcludingAnswer(message) {
  if (message.llm_role !== "assistant" || message.body_json?.tool_calls?.length) {
    return false;
  }
  if (message.attachments?.length) {
    return true;
  }
  const text = getMessagePlainText(message);
  return text !== "" && text !== STREAM_PLACEHOLDER;
}

/**
 * @typedef {Object} ToolRunEntry
 * @property {{ messageIds: number[], total: number, counts: Object }} run
 * @property {boolean} isLeader the message that renders the summary row
 * @property {Set<string>} rowKeys calls of the message shown by the run
 */

/**
 * Group the finished tool rows of each turn into runs, one summary per run.
 *
 * A turn starts at a user message. Inside it, a run is a sequence of tool rows
 * with no other message in between, so text is never hidden or reordered. The
 * runs of a turn are returned only once the whole turn has settled: every call
 * is terminal and, for the latest turn, the assistant has given its answer.
 *
 * @param {Array<Object>} messages Chronological list of thread messages
 * @param {{ isStreaming?: boolean }} [options]
 * @returns {Map<number, ToolRunEntry>} entries by message id
 */
export function computeSettledToolRuns(messages, { isStreaming = false } = {}) {
  const entries = new Map();
  const { toolMessageByCallId, suppressedToolMessageIds } =
    computeThreadToolGrouping(messages);

  const turns = [[]];
  for (const message of messages || []) {
    if (message.model === "llm.thread" && message.llm_role === "user") {
      turns.push([]);
    } else {
      turns.at(-1).push(message);
    }
  }

  turns.forEach((turn, turnIndex) => {
    if (turnIndex === turns.length - 1) {
      const lastToolIndex = turn.findLastIndex((m) => getToolRowKeys(m).length > 0);
      if (isStreaming || !turn.slice(lastToolIndex + 1).some(isConcludingAnswer)) {
        return;
      }
    }
    const turnEntries = new Map();
    const seenKeys = new Set();
    let run = null;
    for (const message of turn) {
      if (suppressedToolMessageIds.has(message.id)) {
        continue;
      }
      const keys = getToolRowKeys(message);
      if (!run || !isCompactToolOnlyMessage(message)) {
        run = { messageIds: [], total: 0, counts: {} };
      }
      if (!keys.length) {
        continue;
      }
      const calls = keys.map((key) => {
        const toolMessage =
          toolMessageByCallId.get(key) || (message.llm_role === "tool" ? message : null);
        return { key, toolMessage, outcome: toolOutcomes.getOutcome(toolMessage) };
      });
      if (calls.some((call) => !call.outcome)) {
        return;
      }
      if (calls.some((call) => toolOutcomes.staysVisible(call.toolMessage))) {
        run = null;
        continue;
      }
      const rowKeys = new Set();
      for (const { key, outcome } of calls) {
        if (!seenKeys.has(key)) {
          seenKeys.add(key);
          rowKeys.add(key);
          run.total++;
          run.counts[outcome] = (run.counts[outcome] || 0) + 1;
        }
      }
      const isLeader = rowKeys.size > 0 && run.total === rowKeys.size;
      run.messageIds.push(message.id);
      turnEntries.set(message.id, { run, isLeader, rowKeys });
    }
    for (const [id, entry] of turnEntries) {
      entries.set(id, entry);
    }
  });
  return entries;
}

/**
 * Text parts of a summary row, e.g. ["8 tools ran", "6 successful", "2 failed"].
 * Categories without calls are left out; the others always add up to the total.
 * @param {{ total: number, counts: Object }} run
 * @returns {string[]}
 */
export function getToolRunSummaryParts({ total, counts }) {
  const allRan = !NOT_RUN_OUTCOMES.some((outcome) => counts[outcome]);
  let title;
  if (allRan) {
    title = total === 1 ? _t("1 tool ran") : _t("%s tools ran", total);
  } else {
    title = total === 1 ? _t("1 tool call") : _t("%s tool calls", total);
  }
  const labels = {
    success: (n) => (n === 1 ? _t("1 successful") : _t("%s successful", n)),
    failed: (n) => (n === 1 ? _t("1 failed") : _t("%s failed", n)),
    denied: (n) => (n === 1 ? _t("1 denied") : _t("%s denied", n)),
    cancelled: (n) => (n === 1 ? _t("1 cancelled") : _t("%s cancelled", n)),
    blocked: (n) => (n === 1 ? _t("1 blocked") : _t("%s blocked", n)),
    expired: (n) => (n === 1 ? _t("1 expired") : _t("%s expired", n)),
    unavailable: (n) => (n === 1 ? _t("1 unavailable") : _t("%s unavailable", n)),
    other: (n) => (n === 1 ? _t("1 without status") : _t("%s without status", n)),
  };
  return [
    title,
    ...Object.keys(labels)
      .filter((outcome) => counts[outcome])
      .map((outcome) => labels[outcome](counts[outcome])),
  ].map(String);
}
