/** @odoo-module **/

import { llmStoreService } from "@llm_thread/services/llm_store_service";

let thread;
let store;
let serverMessages;

const bodies = () => thread.messages.map((message) => message.body);
const confirm = (body) =>
  store.handleStreamMessage(1, {
    type: "message_create",
    message: { id: 8, body, llm_role: "user" },
  });

QUnit.module("llm_thread > Pending message", {
  beforeEach() {
    thread = { id: 1, messages: [] };
    serverMessages = [];
    thread.messages.delete = (message) =>
      thread.messages.splice(
        thread.messages.findIndex((m) => m.id === message.id),
        1
      );
    const insert = (values) => ({ ...values });
    store = llmStoreService.start(
      { services: { rpc: async () => ({}) } },
      {
        orm: {},
        bus_service: { subscribe() {}, start() {} },
        "mail.store": { Thread: { get: () => thread }, Message: { insert } },
        "mail.thread": {
          async fetchNewMessages() {
            thread.messages.push(...serverMessages);
            store.replacePendingBySavedMessage(thread);
          },
        },
        "mail.message": { getNextTemporaryId: () => 7.01 },
        "mail.messaging": { isReady: new Promise(() => {}) },
        notification: { add() {} },
        company: {},
      }
    );
  },
});

QUnit.test("typed text is escaped and keeps its line breaks", (assert) => {
  store.showPendingUserMessage(1, "<img src=x onerror=alert(1)>\nb & c");
  assert.deepEqual(bodies(), ["&lt;img src=x onerror=alert(1)&gt;<br>b &amp; c"]);
});

QUnit.test("the confirmed message replaces the pending one", (assert) => {
  store.showPendingUserMessage(1, "hello");
  store.streamingThreads.add(1);
  confirm("<p>hello</p>");
  assert.deepEqual(bodies(), ["<p>hello</p>"]);
});

QUnit.test("a voice transcript leaves the pending message alone", (assert) => {
  store.showPendingUserMessage(1, "hello");
  confirm("spoken");
  assert.deepEqual(bodies(), ["hello", "spoken"]);
});

QUnit.test("a refetched copy replaces the pending message", async (assert) => {
  store.showPendingUserMessage(1, "hello");
  serverMessages = [{ id: 8, body: "<p>hello</p>", llm_role: "user" }];
  assert.ok(await store.isPendingUserMessageSaved(1));
  assert.deepEqual(bodies(), ["<p>hello</p>"]);
});

QUnit.test("a message the server never got stays pending", async (assert) => {
  thread.messages.push({ id: 7, body: "older", llm_role: "user" });
  store.showPendingUserMessage(1, "hello");
  assert.notOk(await store.isPendingUserMessageSaved(1));
  assert.deepEqual(bodies(), ["older", "hello"]);
});
