import assert from "node:assert/strict";
import { test } from "node:test";
import { dialogSession } from "../web/dialog.js";

for (const beforeToggle of [true, false]) {
  test("a queued close belongs to the previous opening, beforetoggle=" + beforeToggle, () => {
    const dialog = new EventTarget(), destroyed = [];
    let value = "";
    function open(text) {
      const { signal } = dialogSession(dialog);
      assert.equal(value, "");
      value = text;
      dialog.open = true;
      signal.addEventListener("abort", () => { value = ""; destroyed.push(text); });
      return signal;
    }
    function close() {
      if (beforeToggle) dialog.dispatchEvent(Object.assign(new Event("beforetoggle"), { newState: "closed" }));
      dialog.open = false;
      return () => dialog.dispatchEvent(new Event("close"));
    }
    const first = open("旧问题");
    const pending = close();
    assert.equal(first.aborted, beforeToggle);
    const second = open("新问题");
    pending();
    assert.ok(first.aborted && !second.aborted);
    assert.deepEqual(destroyed, ["旧问题"]);
    assert.equal(value, "新问题");
    close()();
    assert.ok(second.aborted);
    assert.equal(value, "");
    assert.deepEqual(destroyed, ["旧问题", "新问题"]);
  });
}

test("closing one temporary tool does not cancel a separate dialog", () => {
  const first = new EventTarget(), second = new EventTarget();
  const a = dialogSession(first), b = dialogSession(second);
  first.dispatchEvent(new Event("close"));
  assert.equal(a.signal.aborted, true);
  assert.equal(b.signal.aborted, false);
  b.abort();
});
