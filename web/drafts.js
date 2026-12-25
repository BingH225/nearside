import { dialogSession } from "./dialog.js";
import { alias, maskDraft, restoreDraft } from "./words.js";

// Vocabulary-free contrasts.
export function signature(text) {
  const line = text.trim();
  const scale = 1 + [...line.replace(/\s+/gu, "")].length / 100;
  const marks = [/\n/g, /[,，、]/g, /[?？]/g, /[!！]/g, /[:：;；]/g, /[–—-]/g, /[()（）]/g,
    /[\u{1f300}-\u{1faff}\u2600-\u27bf]/gu];
  return [Number(/[.。]$/u.test(line)), ...marks.map((re) => Math.log1p((line.match(re)?.length || 0) / scale))];
}

export function feedback(replies, index, edited) {
  const others = replies.filter((_, i) => i !== index).map(signature);
  const change = signature(edited).map((v, i) => v - others.reduce((sum, row) => sum + row[i], 0) / others.length);
  const norm = Math.hypot(...change);
  return norm <= 1e-6 ? null : change.map((v) => v / Math.max(1, norm));
}

export function rank(replies, { count, weights }) {
  if (count < 3) return replies.slice();
  const score = (text) => signature(text).reduce((sum, value, i) => sum + value * weights[i], 0);
  return replies.slice().sort((a, b) => score(b) - score(a));
}

export function openDrafts(dialog, mock, request) {
  const get = (id) => dialog.querySelector("#draft-" + id);
  const life = dialogSession(dialog);
  const on = (el, type, fn) => el.addEventListener(type, fn, {signal: life.signal});
  const status = get("status"), result = get("result"), form = get("form");
  const options = get("options"), final = get("final"), learn = get("learn");
  const scene = get("scene"), intent = get("intent"), fill = get("fill"), preview = get("preview");
  const words = [];
  let field = intent, payload = null;
  let style = null, replies = [], saved = [], selected = 0, busy = false, learned = false;
  const call = (method, path, data) => request(method, path, data, life.signal);

  function state() {
    get("generate").disabled = busy || !payload;
    get("mask").disabled = busy || !alias(words.length);
    get("reset").hidden = !style?.count;
    get("reset").disabled = busy;
    const count = style?.count ?? 0;
    get("count").textContent = style ? (count === 3 ? "按最近 3 次选择排序" : "写法学习 " + count + " / 3") : "原始顺序";
    const local = words.length > 0;
    learn.hidden = local;
    learn.disabled = local || busy || learned || !style || !final.value.trim();
    learn.textContent = learned ? "已记住" : "记住写法";
    const pending = local && /[〔〕]/u.test(final.value);
    fill.hidden = !pending;
    fill.disabled = !pending || !payload || restoreDraft(final.value, payload.intent, words) === null;
    get("copy").disabled = pending || !final.value.trim();
    get("advice").textContent = !local ? "学习仅保存标点、分行等统计量。复制不会学习。"
      : pending && fill.disabled ? "代号与原意不一致，请手动改写或换一句。"
      : "这组不学习写法。请核对对象、语义和原词后再复制。";
    get("back").disabled = busy;
  }

  async function run(operation) {
    if (busy) return;
    busy = true;
    state();
    try {
      await operation();
    } catch (error) {
      if (life.signal.aborted) return;
      if (error.status === 409) style = null;
      status.textContent = error.status ? error.message : "没有连接上，文字仍在这里。";
    } finally {
      busy = false;
      if (!life.signal.aborted) state();
    }
  }

  function choose(i) {
    selected = i;
    final.value = saved[i];
    status.textContent = "";
    for (const [j, btn] of [...options.children].entries()) btn.setAttribute("aria-pressed", String(i === j));
    state();
  }

  function refresh() {
    get("local").hidden = !words.length;
    get("note").textContent = words.length ? "只替换两栏中完全相同的字。请核对预览，别名和上下文仍可透露身份。"
      : mock ? "演示写法只在本页生效。" : "来信和原意交给分身拟稿，不代发，不入聊天。";
    preview.textContent = status.textContent = "";
    try {
      payload = maskDraft(scene.value.trim(), intent.value.trim(), words);
      if (words.length) {
        const context = payload.scene ? "来信 · " + payload.scene + "\n" : "";
        preview.textContent = context + "原意 · " + payload.intent;
      }
    } catch (error) {
      payload = null;
      status.textContent = error.message;
    }
    state();
  }

  function showWords() {
    get("words").replaceChildren(...words.map((word, i) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.textContent = alias(i) + " " + word + " ×";
      chip.setAttribute("aria-label", "取消替换 " + word);
      chip.onclick = () => { words.splice(i, 1); showWords(); };
      return chip;
    }));
    refresh();
  }

  for (const box of [scene, intent]) {
    on(box, "focus", () => { field = box; });
    on(box, "input", refresh);
  }
  on(get("mask"), "click", () => {
    const word = field.value.slice(field.selectionStart, field.selectionEnd).trim();
    if (!word) { status.textContent = "请先在来信或原意里选中一个词。"; return; }
    if (!words.includes(word)) words.push(word);
    showWords();
  });
  on(form, "submit", (event) => {
    event.preventDefault();
    if (busy || form.hidden) return;
    const seen = preview.textContent;
    refresh();
    if (!payload) return;
    if (preview.textContent !== seen) { status.textContent = "内容有变，请核对预览再试。"; return; }
    if (!payload.intent) { intent.focus(); return; }
    run(async () => {
      status.textContent = "分身正在试几种说法…";
      form.inert = true;
      let data;
      try { data = await call("POST", "/draft", payload); }
      finally { if (!life.signal.aborted) form.inert = false; }
      if (!dialog.open || life.signal.aborted) return;
      replies = rank(data.replies, style || {count: 0});
      saved = replies.slice();
      learned = false;
      options.textContent = "";
      replies.forEach((text, i) => {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = text;
        button.onclick = () => choose(i);
        options.append(button);
      });
      status.textContent = "";
      form.hidden = true;
      result.hidden = false;
      choose(0);
      dialog.scrollTop = 0;
    });
  });
  on(final, "input", () => { saved[selected] = final.value; status.textContent = ""; state(); });
  on(fill, "click", () => {
    if (fill.disabled) return;
    const restored = restoreDraft(final.value, payload.intent, words);
    if (restored === null) return;
    final.value = saved[selected] = restored;
    state();
    final.focus();
  });
  on(get("copy"), "click", async () => {
    if (get("copy").disabled) return;
    try {
      await navigator.clipboard.writeText(final.value);
      if (!life.signal.aborted) status.textContent = "已复制。";
    } catch {
      if (life.signal.aborted) return;
      final.focus();
      final.select();
      status.textContent = "已选中文字，请手动复制。";
    }
  });
  on(learn, "click", () => {
    if (words.length) return;
    const delta = feedback(replies, selected, final.value);
    if (!delta) { status.textContent = "这次写法没有可区分的变化，未记录。"; return; }
    run(async () => {
      style = await call("POST", "/writing-style", {revision: style.revision, delta});
      if (life.signal.aborted) return;
      learned = true;
      status.textContent = style.count < 3 ? "已记住。满 3 次后开始排序。" : "下一组会按最近的写法排序。";
    });
  });
  on(get("reset"), "click", () => {
    if (!window.confirm("清空分身记住的写法，恢复默认顺序？")) return;
    run(async () => {
      style = await call("POST", "/writing-style", {revision: style.revision, delta: null});
      if (life.signal.aborted) return;
      learned = false;
      status.textContent = "已清空，从下一组恢复原始顺序。";
    });
  });
  on(get("back"), "click", () => {
    options.textContent = final.value = status.textContent = "";
    replies = saved = [];
    result.hidden = true;
    form.hidden = false;
    refresh();
    get("intent").focus();
  });
  on(get("close"), "click", () => dialog.close());
  life.signal.addEventListener("abort", () => {
    form.reset();
    form.inert = false;
    get("words").replaceChildren();
    words.length = 0;
    preview.textContent = "";
    payload = null;
    options.textContent = final.value = status.textContent = get("count").textContent = "";
    replies = saved = [];
    style = null;
  });

  form.hidden = false;
  result.hidden = true;
  get("protect").hidden = false;
  refresh();
  dialog.showModal();
  run(async () => { style = await call("GET", "/writing-style"); });
}
