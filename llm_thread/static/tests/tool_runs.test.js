/** @odoo-module **/

import {
  computeSettledToolRuns,
  getToolRunSummaryParts,
  toolOutcomes,
} from "@llm_thread/utils/tool_grouping";
import { patchWithCleanup } from "@web/../tests/helpers/utils";

let nextId;

const post = (llm_role, values = {}) => ({
  id: nextId++,
  model: "llm.thread",
  llm_role,
  body: "",
  attachments: [],
  linkPreviews: [],
  ...values,
});
const user = (body = "question") => post("user", { body });
const answer = (body = "answer") => post("assistant", { body });
const request = (ids, body = "") =>
  post("assistant", {
    body,
    body_json: { tool_calls: ids.map((id) => ({ id, function: { name: "same_tool" } })) },
  });
const result = (tool_call_id, status = "completed", values = {}) =>
  post("tool", { body: "Executing", body_json: { tool_call_id, status, ...values } });

/** Summary texts of the runs, in display order. */
function summaries(messages, options) {
  return [...computeSettledToolRuns(messages, options).values()]
    .filter((entry) => entry.isLeader)
    .map((entry) => getToolRunSummaryParts(entry.run).join(" · "));
}

QUnit.module("llm_thread > Tool runs", {
  beforeEach() {
    nextId = 1;
  },
});

QUnit.test("eight calls over two rounds give one summary", (assert) => {
  const first = ["a", "b", "c", "d"];
  const second = ["e", "f", "g", "h"];
  const messages = [
    user(),
    request(first),
    ...[...first].reverse().map((id) => result(id, id === "b" ? "error" : "completed")),
    request(second),
    ...second.map((id) => result(id, id === "h" ? "failed" : "completed")),
    answer(),
  ];
  assert.deepEqual(summaries(messages), ["8 tools ran · 6 successful · 2 failed"]);
  const [entry] = computeSettledToolRuns(messages).values();
  assert.deepEqual(entry.run.messageIds, [messages[1].id, messages[6].id]);
});

QUnit.test("zero, one, all-success and all-failure runs", (assert) => {
  assert.deepEqual(summaries([]), []);
  assert.deepEqual(summaries([user(), answer()]), []);
  assert.deepEqual(summaries([user(), request(["a"]), result("a"), answer()]), [
    "1 tool ran · 1 successful",
  ]);
  assert.deepEqual(
    summaries([user(), request(["a", "b"]), result("a"), result("b"), answer()]),
    ["2 tools ran · 2 successful"]
  );
  assert.deepEqual(
    summaries([
      user(),
      request(["a", "b"]),
      result("a", "error"),
      result("b", "failed"),
      answer(),
    ]),
    ["2 tools ran · 2 failed"]
  );
});

QUnit.test("every terminal status is counted once and adds up", (assert) => {
  const statuses = [
    "completed",
    "error",
    "failed",
    "declined",
    "denied",
    "rejected",
    "cancelled",
    "canceled",
    "blocked",
    "policy_blocked",
    "expired",
    "timeout",
    "timed_out",
    "unavailable",
    undefined,
  ];
  const messages = [
    user(),
    request(statuses.map((_, index) => `call_${index}`)),
    ...statuses.map((status, index) =>
      result(`call_${index}`, "", { status, result: "legacy" })
    ),
    answer(),
  ];
  assert.deepEqual(summaries(messages), [
    "15 tool calls · 1 successful · 2 failed · 3 denied · 2 cancelled · 2 blocked" +
      " · 3 expired · 1 unavailable · 1 without status",
  ]);
  const [{ run }] = computeSettledToolRuns(messages).values();
  assert.strictEqual(
    Object.values(run.counts).reduce((sum, count) => sum + count, 0),
    run.total
  );
});

QUnit.test("open or unknown statuses keep all rows of the turn visible", (assert) => {
  for (const status of [
    "requested",
    "executing",
    "awaiting_approval",
    "client_pending",
    "mcp_auth_pending",
    "voice_awaiting_consent",
    "some_future_status",
  ]) {
    const messages = [
      user(),
      request(["a"]),
      result("a"),
      answer("interim"),
      request(["b"]),
      result("b", status),
      answer(),
      user("next question"),
    ];
    assert.deepEqual(summaries(messages), [], status);
  }
  assert.deepEqual(summaries([user(), request(["a"]), answer()]), [], "no result yet");
});

QUnit.test("the latest turn settles with its answer, not between rounds", (assert) => {
  const messages = [user(), request(["a"]), result("a")];
  assert.deepEqual(summaries(messages), [], "the next round may follow");
  messages.push(answer("Thinking..."));
  assert.deepEqual(summaries(messages), [], "placeholder of a starting answer");
  messages[3].body = "The answer";
  assert.deepEqual(summaries(messages, { isStreaming: true }), [], "still streaming");
  assert.deepEqual(summaries(messages), ["1 tool ran · 1 successful"]);
  messages.push(request(["b"]));
  assert.deepEqual(summaries(messages), [], "reactivated by a new call");
  messages.push(result("b"), user("next"));
  assert.deepEqual(
    summaries(messages, { isStreaming: true }),
    ["1 tool ran · 1 successful", "1 tool ran · 1 successful"],
    "earlier turns stay collapsed while the next one streams"
  );
});

QUnit.test("text splits runs and turns are never merged", (assert) => {
  const messages = [
    user(),
    request(["a"]),
    result("a"),
    request(["b", "c"], "Interim finding"),
    result("b"),
    result("c", "error"),
    request(["d"]),
    result("d"),
    post(false, { body: "Colleague note" }),
    request(["e"]),
    result("e"),
    answer(),
    user(),
    request(["f"]),
    result("f"),
    answer(),
  ];
  assert.deepEqual(summaries(messages), [
    "1 tool ran · 1 successful",
    "3 tools ran · 2 successful · 1 failed",
    "1 tool ran · 1 successful",
    "1 tool ran · 1 successful",
  ]);
  const entries = computeSettledToolRuns(messages);
  assert.notOk(entries.has(messages[8].id));
  assert.notOk(entries.has(messages[11].id));
});

QUnit.test("retries, repeated requests, orphans and legacy messages", (assert) => {
  const messages = [
    user(),
    request(["a"]),
    result("a", "error"),
    result("a", "completed"),
    request(["a"]),
    result("orphan", "error"),
    result("orphan", "completed"),
    post("tool", { body: "legacy result" }),
    answer(),
  ];
  assert.deepEqual(summaries(messages), ["3 tools ran · 2 successful · 1 without status"]);
  const entries = computeSettledToolRuns(messages);
  assert.strictEqual(entries.get(messages[4].id).rowKeys.size, 0, "the repeat has no row");
  const rows = [...entries.values()].reduce((sum, entry) => sum + entry.rowKeys.size, 0);
  assert.strictEqual(rows, 3, "as many rows as counted calls");
});

QUnit.test("rows that belong to the conversation are not collapsed", (assert) => {
  patchWithCleanup(toolOutcomes, {
    staysVisible: (message) => message?.body_json.tool_call_id === "question",
  });
  const messages = [
    user(),
    request(["a"]),
    result("a"),
    request(["question"]),
    result("question"),
    request(["b"]),
    result("b"),
    answer(),
  ];
  assert.deepEqual(summaries(messages), [
    "1 tool ran · 1 successful",
    "1 tool ran · 1 successful",
  ]);
  assert.notOk(computeSettledToolRuns(messages).has(messages[3].id));
});
