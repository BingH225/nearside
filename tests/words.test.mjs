import assert from "node:assert/strict";
import { test } from "node:test";
import { alias, maskDraft, restoreDraft } from "../web/words.js";

test("mask a word everywhere, not just in the selected input", () => {
  const words = ["桥边", "🪁放映社", "林舟"];
  const msg = maskDraft("🪁放映社要借《桥边》", "《桥边》我想先给林舟看，林舟答应了。", words);
  assert.deepEqual(msg, {scene: "〔乙〕要借《〔甲〕》", intent: "《〔甲〕》我想先给〔丙〕看，〔丙〕答应了。"});
  assert.equal(restoreDraft(msg.intent, msg.intent, words), "《桥边》我想先给林舟看，林舟答应了。");
  assert.equal(alias(4), undefined);
});

test("longer overlapping words win and replacement syntax stays literal", () => {
  const words = ["阿兰", "阿兰社", "$&", ".+?[]()\\^{}"];
  const payload = maskDraft("阿兰社", words.join(" "), words);
  assert.deepEqual(payload, {scene: "〔乙〕", intent: "〔甲〕 〔乙〕 〔丙〕 〔丁〕"});
  assert.equal(restoreDraft(payload.intent, payload.intent, words), words.join(" "));
});

test("only an intact sequence from the intent can fill the final draft", () => {
  const words = ["青", "蓝", "紫"];
  const target = "〔甲〕请〔乙〕来";
  for (const response of [
    "〔甲〕", "〔丙〕请〔乙〕来", "〔乙〕请〔甲〕来", "〔甲〕〔甲〕请〔乙〕来", "〔甲〕[乙]",
    target + "〔丁〕", target + "〔", target + "〔假〕", target + "〕", "〔甲〕请〔乙\u200b〕来",
  ]) assert.equal(restoreDraft(response, target, words), null);
  assert.equal(restoreDraft("〔甲〕", "谢谢", words), null);
  assert.equal(restoreDraft("〔乙〕", "〔乙〕", ["青"]), null);
  assert.equal(restoreDraft("〔甲〕拒绝了〔乙〕", target, words), "青拒绝了蓝");
});

test("collisions, reserved markers and overflow fail without falling back to plaintext", () => {
  for (const bad of ["", "\n", "甲", "词".repeat(61), "\ud800", "前\n后"]) {
    assert.throws(() => maskDraft(bad, "好", [bad]));
  }
  assert.throws(() => maskDraft("〔甲〕", "好", ["小王"]));
  assert.throws(() => maskDraft("", "好", [..."一二三四五"]));
  assert.throws(() => maskDraft("", "林".repeat(101), ["林"]));
  assert.throws(() => maskDraft("林".repeat(201), "好", ["林"]));
  assert.equal(restoreDraft("〔甲〕".repeat(11), "〔甲〕".repeat(11), ["星".repeat(60)]), null);
  assert.deepEqual(maskDraft("例〔原样〕", "保留", []), {scene:"例〔原样〕",intent:"保留"});
});

test("local masking does not claim to catch spelling or normalization variants", () => {
  assert.deepEqual(maskDraft("Lee & LEE", "Lin / Lín", ["Lee", "Lin"]), {
    scene: "〔甲〕 & LEE", intent: "〔乙〕 / Lín",
  });
});
