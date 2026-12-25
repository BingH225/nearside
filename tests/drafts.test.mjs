import assert from "node:assert/strict";
import { test } from "node:test";
import { feedback, rank, signature } from "../web/drafts.js";

const texts = ["改天吧。", "改天吧", "改天吧！", "改天吧 🙂"];
const weights = (delta) => ({count: 3, weights: delta.map((x) => 3 * x)});

test("each contrast is bounded, lexical substitutions alone give no learning signal", () => {
  assert.deepEqual(signature("海边散步"), signature("纸船漂流"));
  assert.equal(feedback(["蓝色", "黄色", "天空", "彩虹"], 1, "雨后"), null);
  const result = feedback(texts, 2, "嗯？！😄".repeat(90));
  assert.equal(result.length, 9);
  assert.ok(Math.abs(Math.hypot(...result) - 1) < 1e-9);
  assert.ok(result.every((v) => typeof v === "number" && Number.isFinite(v)));
});

test("no ordering until three contrasts, and serving never removes or rewrites an option", () => {
  const state = weights(feedback(texts, 2, texts[2]));
  for (const count of [0, 1, 2]) assert.deepEqual(rank(texts, {...state, count}), texts);
  const ranked = rank(texts, state);
  assert.equal(ranked[0], "改天吧！");
  assert.equal(texts[0], "改天吧。");
  assert.deepEqual(ranked.sort(), [...texts].sort());
  assert.equal(rank(["到家了", "到了。", "我到了！", "到啦🙂"], state)[0], "我到了！");
});

test("local edits move the ranking, preserving stable ties", () => {
  const state = weights(feedback(texts, 0, "我这边可以\n你呢？"));
  const drafts = ["这周没空", "这周不行", "这周不行\n下周呢？", "过几天吧。"];
  assert.deepEqual(rank(drafts, state).slice(0, 3), [drafts[2], drafts[0], drafts[1]]);
});
