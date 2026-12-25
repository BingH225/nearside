import { dialogSession } from "./dialog.js";

// Only send search receipts back. The server rechecks visibility and resolves the text.
export function recallRequest(question, selected) {
  return { question, use: Array.from(selected.values(), ({ query, key }) => ({ query, key })) };
}

export function openRecall(dialog, partner, mock, ask, question) {
  const get = id => dialog.querySelector("#recall-" + id);
  const search = get("search"), items = get("items"), status = get("status");
  const picker = get("picker"), results = get("results"), replies = get("replies");
  const life = dialogSession(dialog), chosen = new Map();
  const on = (el, event, fn) => el.addEventListener(event, fn, { signal: life.signal });
  let busy = false;
  get("question").textContent = question;
  get("note").textContent = mock ? "仅用演示记忆和预设回复。" :
    "最多挑三条。查找不用模型。试答时，" + partner + "只带角色设定、这句草稿和你勾选的记忆。试答不进私聊。";

  function refresh() {
    search.disabled = busy;
    get("find").disabled = busy || !search.value.trim();
    const submit = get("ask");
    submit.disabled = busy;
    submit.textContent = chosen.size ? "带 " + chosen.size + " 条记忆试答" : "不带记忆试答";
    for (const box of items.querySelectorAll("input")) box.disabled = busy || (!box.checked && chosen.size >= 3);
  }

  function showOptions(query, choices) {
    const options = new Map(chosen);
    for (const item of choices) if (!options.has(item.key)) options.set(item.key, { ...item, query });
    items.replaceChildren();
    for (const [key, item] of options) {
      const label = document.createElement("label"), box = document.createElement("input");
      box.type = "checkbox";
      box.checked = chosen.has(key);
      box.onchange = () => {
        if (box.checked) chosen.set(key, item);
        else chosen.delete(key);
        refresh();
      };
      label.append(box, item.text);
      items.append(label);
    }
    items.scrollTop = 0;
    if (!choices.length) status.textContent = "没找到可以用的短记忆，可以换个词查。";
  }

  function showReply(text) {
    const article = document.createElement("article");
    const heading = document.createElement(chosen.size ? "details" : "strong");
    if (chosen.size) {
      const summary = document.createElement("summary");
      summary.textContent = "带了 " + chosen.size + " 条记忆";
      heading.append(summary);
      for (const choice of chosen.values()) {
        const fact = document.createElement("p");
        fact.textContent = choice.text;
        heading.append(fact);
      }
    } else heading.textContent = "只看这句草稿";
    const p = document.createElement("p");
    p.textContent = text;
    article.append(heading, p);
    replies.append(article);
    if (replies.childElementCount > 2) replies.firstElementChild.remove();
    picker.hidden = true;
    results.hidden = false;
    get("change").focus({ preventScroll: true });
    article.scrollIntoView({ block: "nearest" });
  }

  async function request(lookup, query = search.value.trim()) {
    if (busy) return;
    if (lookup && !query) return;
    busy = true;
    refresh();
    status.textContent = lookup ? "正在查找…" : "正在试答…";
    try {
      const data = await ask(lookup ? { query } : recallRequest(question, chosen), life.signal);
      if (!dialog.open || life.signal.aborted) return;
      status.textContent = "";
      if (lookup) showOptions(query, data.items);
      else showReply(data.say);
    } catch (err) {
      if (life.signal.aborted || !dialog.open) return;
      if (err.status === 409) {
        items.replaceChildren();
        replies.replaceChildren();
        chosen.clear();
        status.textContent = err.message + "。";
      } else status.textContent = err.status === 429 ? "上次请求还没结束，稍后再试。" : "没有收到结果，请重试。";
    } finally {
      if (!life.signal.aborted && dialog.open) {
        busy = false;
        refresh();
      }
    }
  }

  on(get("form"), "submit", event => { event.preventDefault(); request(true); });
  on(search, "input", refresh);
  on(get("ask"), "click", () => request(false));
  on(get("change"), "click", () => {
    results.hidden = true;
    picker.hidden = false;
    (items.querySelector("input") || search).focus();
  });
  on(get("close"), "click", () => dialog.close());
  life.signal.addEventListener("abort", () => {
    chosen.clear();
    items.replaceChildren();
    replies.replaceChildren();
    search.value = status.textContent = get("question").textContent = get("note").textContent = "";
  });
  picker.hidden = false;
  results.hidden = true;
  dialog.showModal();
  request(true, Array.from(question).slice(0, 160).join("").replace(/[\r\n]/g, " "));
}
