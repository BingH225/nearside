import assert from "node:assert/strict";
import { test } from "node:test";
import { recallRequest } from "../web/recall.js";

test("a search can contribute one item without sharing other matches or old replies", () => {
  const choices = new Map(), question = "这次去哪里？";
  assert.deepEqual(recallRequest(question, choices), { question, use: [] });
  for (const [key, query] of [["abc", "朋友"], ["def", "上次"]]) {
    choices.set(key, { key, query, text: "不回传正文", reply: "不回传旧答" });
  }
  const initial = recallRequest(question, choices);
  choices.delete("abc");
  assert.deepEqual(recallRequest(question, choices), { question, use: [{ query: "上次", key: "def" }] });
  assert.deepEqual(initial.use, [{ query: "朋友", key: "abc" }, { query: "上次", key: "def" }]);
});
