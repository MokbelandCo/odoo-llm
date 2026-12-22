/** @odoo-module **/

import { llmStoreService } from "@llm_thread/services/llm_store_service";
import { mockTimeout } from "@web/../tests/helpers/utils";

let shown;
let store;
let clock;

const send = (type, id, body) =>
  store.handleStreamMessage(1, { type, message: { id, body } });

QUnit.module("llm_thread > Streamed chunks", {
  beforeEach() {
    shown = [];
    clock = mockTimeout();
    store = llmStoreService.start(
      // Other modules patch the service and read `env.services`.
      { services: { rpc: async () => ({}) } },
      {
        orm: {},
        bus_service: { subscribe() {}, start() {} },
        "mail.store": { Thread: { get: () => undefined } },
        "mail.thread": {},
        "mail.message": {},
        "mail.messaging": { isReady: new Promise(() => {}) },
        notification: { add() {} },
        company: {},
      }
    );
    store.insertMailMessage = ({ id, body }) => {
      shown.push(`${id}:${body}`);
      return null;
    };
  },
});

QUnit.test("a burst shows the first and the newest chunk", async (assert) => {
  for (let i = 1; i <= 50; i++) {
    send("message_chunk", 7, `text ${i}`);
  }
  assert.deepEqual(shown, ["7:text 1"]);
  await clock.advanceTime(100);
  assert.deepEqual(shown, ["7:text 1", "7:text 50"]);
});

QUnit.test("the final update is shown last and at once", async (assert) => {
  send("message_chunk", 7, "a");
  send("message_chunk", 7, "ab");
  send("message_update", 7, "abc");
  assert.deepEqual(shown, ["7:a", "7:ab", "7:abc"]);
  await clock.advanceTime(500);
  assert.strictEqual(shown.length, 3, "no late chunk replaces the final text");
});

QUnit.test("stopping keeps the text received so far", async (assert) => {
  send("message_chunk", 7, "a");
  send("message_chunk", 7, "ab");
  store.stopStreaming(1);
  assert.deepEqual(shown, ["7:a", "7:ab"]);
});

QUnit.test("chunks of two messages do not replace each other", async (assert) => {
  send("message_chunk", 7, "a");
  send("message_chunk", 7, "ab");
  send("message_chunk", 8, "x");
  await clock.advanceTime(100);
  assert.deepEqual(shown, ["7:a", "7:ab", "8:x"]);
});
