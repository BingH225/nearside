import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { test } from "node:test";
import { openInbox } from "../web/mail.js";

globalThis.crypto ??= webcrypto;

function element() {
  return {
    children: [], classList: { toggle() {} },
    append(...items) { this.children.push(...items); },
    replaceChildren() { this.children = []; },
    remove() {},
  };
}

function browser(persist) {
  const keys = new Map(), steps = [];
  const define = (name, value) => Object.defineProperty(globalThis, name, { configurable: true, value });
  define("window", new EventTarget());
  define("document", Object.assign(new EventTarget(), { createElement: element }));
  define("navigator", { storage: { persist: async () => { steps.push("persist"); return persist; } } });
  define("indexedDB", { open() {
    const request = { result: { close() {}, transaction() {
      const tx = { objectStore: () => ({
        get: n => ({ result: keys.get(n) }),
        put: (value, n) => { keys.set(n, value); steps.push("key"); return { result: n }; },
      }) };
      queueMicrotask(() => tx.oncomplete());
      return tx;
    } } };
    queueMicrotask(() => request.onsuccess());
    return request;
  } });
  return { keys, steps };
}

// The server's own rule: another key needs a paused box without stored letters.
function server(box, steps) {
  return async (method, path, change) => {
    if (change?.enable) {
      steps.push("enable");
      if (change.enable !== box.n && (box.active || box.letters.length)) throw new Error("box_busy");
      Object.assign(box, { n: change.enable, active: true });
    }
    if (change?.pause) box.active = false;
    if (change?.remove) box.letters = box.letters.filter(item => item.id !== change.remove);
    return { ...box, total: box.letters.length };
  };
}

async function open(box, steps) {
  const parts = {};
  const dialog = Object.assign(new EventTarget(), {
    querySelector: id => parts[id.slice(6)] ??= element(),
    showModal() { this.open = true; },
  });
  openInbox(dialog, server(box, steps), () => {});
  const idle = async () => { while (parts.action.disabled) await new Promise(setImmediate); };
  await idle();
  return { ...parts, click: async button => { button.onclick(); await idle(); } };
}

for (const persist of [true, false]) {
  test("enabling letters asks to keep the key before saving it, granted=" + persist, async () => {
    const { keys, steps } = browser(persist), box = { n: null, active: false, letters: [] };
    const inbox = await open(box, steps);
    await inbox.click(inbox.action);
    assert.deepEqual(steps, ["persist", "key", "enable"]);
    assert.ok(box.active && keys.has(box.n));
    if (persist) assert.equal(inbox.status.textContent, "");
    else assert.match(inbox.status.textContent, /已开通，但.*没有同意长期保存密钥/);
  });
}

test("a lost key leads through pausing and clearing old letters to a new key", async () => {
  const { keys, steps } = browser(true);
  const box = { n: "lost", active: true, letters: [{ id: 1, sent_at: 1700000000 }] };
  const inbox = await open(box, steps);
  assert.match(inbox.hint.textContent, /密钥已被清除.*先暂停接收、删除旧信，再重新开通/);
  assert.equal(inbox.action.textContent, "暂停接收新信");
  await inbox.click(inbox.action);
  assert.match(inbox.hint.textContent, /密钥已被清除/);
  assert.equal(inbox.action.hidden, true);
  const [, read, remove] = inbox.list.children[0].children[0].children;
  assert.equal(read.disabled, true);
  remove.onclick();
  await inbox.click(remove);
  assert.equal(inbox.action.hidden, false);
  await inbox.click(inbox.action);
  assert.ok(box.active && box.n !== "lost" && keys.has(box.n));
});
