/** @odoo-module **/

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
