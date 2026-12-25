import { createRecipient, seal, unseal } from "./letter.js";
import { dialogSession } from "./dialog.js";

// Keep keys by public modulus. Two tabs racing to enroll cannot replace one another's key.
function localKey(n, value) {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open("nearside-letters", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("keys");
    open.onerror = open.onblocked = () => reject(new Error("浏览器无法打开本地收信库"));
    open.onsuccess = () => {
      const db = open.result;
      try {
        const tx = db.transaction("keys", value ? "readwrite" : "readonly");
        const keys = tx.objectStore("keys");
        const result = value ? keys.put(value, n) : keys.get(n);
        tx.oncomplete = () => resolve(result.result);
        tx.onabort = () => reject(new Error("浏览器无法保存收信设置"));
      } catch (error) { reject(error); }
      finally { db.close(); }
    };
  });
}

function sheet(dialog) {
  const controller = dialogSession(dialog);
  const { signal } = controller;
  const get = id => dialog.querySelector("#mail-" + id);
  const status = get("status"), list = get("list"), text = get("text"), action = get("action");
  const live = () => dialog.open && !signal.aborted;
  const close = () => {
    if (live()) dialog.close();
    controller.abort();
  };
  action.disabled = list.inert = text.readOnly = false;
  action.className = "btn primary";
  get("close").onclick = close;
  let busy = false;
  async function run(work) {
    if (busy || !live()) return;
    busy = true;
    action.disabled = list.inert = text.readOnly = true;
    status.textContent = "请稍候…";
    try {
      const message = await work();
      if (live()) status.textContent = message || "";
    } catch (error) {
      if (live()) status.textContent = error.status || error.constructor === Error
        ? error.message : "浏览器未完成操作，请检查本站存储权限后重试。";
    } finally {
      busy = false;
      if (live()) action.disabled = list.inert = text.readOnly = false;
    }
  }
  signal.addEventListener("abort", () => {
    list.replaceChildren();
    text.value = status.textContent = "";
    text.hidden = action.hidden = true;
    text.oninput = action.onclick = get("close").onclick = null;
  });
  window.addEventListener("pagehide", close, { signal });
  dialog.showModal();
  return { signal, get, list, action, text, live, run };
}

export function writeLetter(dialog, session, post) {
  const { get, action, text, live, run } = sheet(dialog);
  let envelope;
  get("kicker").textContent = "访客来信";
  function show(letter) {
    const fresh = letter.state === "open", withdrawn = letter.state === "withdrawn";
    get("title").textContent = fresh ? "写给本人" : withdrawn ? "信已撤下" : "信已投递";
    get("hint").textContent = fresh
      ? "这封信会在浏览器里加密，由本人登记的浏览器打开。分身看不到正文，信也不会进入聊天记录。"
      : withdrawn ? "服务器已撤下信件。本人此前取走的副本无法收回。"
      : "服务器已暂存这封信。本人可能还没看到，也不一定会回复。";
    get("foot").textContent = fresh
      ? "每次会话限一封，占 1 条额度。保留 7 天。网站仍能看到投递时间和会话。普通聊天会另行留档。"
      : withdrawn ? "本次会话的投递额度已用完。" : "会话有效时可以撤下服务器副本。已经取走的内容无法撤回，撤下后不能重投。";
    text.hidden = !fresh;
    text.value = "";
    envelope = null;
    action.hidden = withdrawn;
    action.classList.toggle("primary", fresh);
    action.classList.toggle("ghost", !fresh);
    action.textContent = fresh ? "加密投递" : "撤下服务器副本";
    let confirming = false;
    action.onclick = () => run(async () => {
      if (!fresh && !confirming) {
        confirming = true;
        action.textContent = "确认撤下";
        return "撤下后不能重投。";
      }
      if (fresh) {
        if (!text.value.trim() || [...text.value].length > session.limit) return "请写 1 到 " + session.limit + " 个字。";
        envelope ??= await seal(letter.n, text.value);
      }
      if (!live()) return;
      const result = await post(fresh ? { envelope } : { withdraw:true });
      if (live()) show(result.letter);
    });
    if (fresh) {
      text.oninput = () => {
        envelope = null;
        get("status").textContent = [...text.value].length + " / " + session.limit;
      };
      text.oninput();
      text.focus();
    }
  }
  show(session.letter);
}

export function openInbox(dialog, request, showCount) {
  const { get, action, list, signal, live, run } = sheet(dialog);
  get("kicker").textContent = "仅本人可管理";
  get("title").textContent = "访客来信";
  get("hint").textContent = "";
  get("foot").textContent = "来信独立于聊天，最多保留 7 天。仅在自己的常用浏览器开通。清除站点数据或丢失设备后，旧信无法恢复。";
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && live()) dialog.close();
  }, { signal });

  async function refresh(change) {
    const box = await request(change ? "POST" : "GET", "/letters", change, signal);
    if (!live()) return;
    showCount(box.total);
    const key = box.n && await localKey(box.n);
    if (!live()) return;
    const unavailable = box.n && !key;
    get("title").textContent = box.total ? "访客来信 · " + box.total : "访客来信";
    get("hint").textContent = unavailable && (box.total || box.active)
      ? "这台浏览器没有收信密钥。若是在别处开通的，请回那里读信。若密钥已被清除，旧信无法再打开，请先暂停接收、删除旧信，再重新开通。"
      : box.active ? (box.total ? "点开一封信，在本机读原文。" : "这台浏览器正在收信，还没有新来信。")
      : "开通后，访客可以另写一封信给你。密钥留在这台浏览器，分身不会读信。";
    list.replaceChildren();
    function addLetter(item) {
      const row = document.createElement("article"), bar = document.createElement("header");
      const time = document.createElement("time"), note = document.createElement("p");
      const read = document.createElement("button"), remove = document.createElement("button");
      time.textContent = new Date(item.sent_at*1000).toLocaleString("zh-CN", {
        month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit",
      });
      read.className = remove.className = "link-btn";
      note.hidden = true;
      note.dir = "auto";
      read.textContent = "读信";
      read.disabled = !key;
      read.onclick = () => run(async () => {
        if (note.hidden) {
          let letter;
          try {
            letter = await request("POST", "/letters", { read:item.id }, signal);
          } catch (error) {
            if (live() && error.status === 410) await refresh();
            throw error;
          }
          if (!live()) return;
          try {
            const plain = await unseal(key, letter.envelope);
            if (!live()) return;
            note.textContent = plain;
          } catch { return "这封信打不开，内容可能不完整。"; }
        } else note.textContent = "";
        note.hidden = !note.hidden;
        read.textContent = note.hidden ? "读信" : "收起";
      });
      remove.textContent = "删除";
      remove.onclick = () => {
        if (remove.textContent === "删除") remove.textContent = "确认删除";
        else run(() => refresh({ remove:item.id }));
      };
      remove.onblur = () => { remove.textContent = "删除"; };
      bar.append(time, read, remove);
      row.append(bar, note);
      list.append(row);
    }
    const more = document.createElement("button");
    more.className = "link-btn";
    more.textContent = "查看较早的来信";
    let offset = 0;
    function showNext() {
      more.remove();
      box.letters.slice(offset, offset+20).forEach(addLetter);
      offset += 20;
      if (offset < box.total) list.append(more);
    }
    more.onclick = showNext;
    showNext();
    action.hidden = !box.active && unavailable && box.total > 0;
    action.textContent = box.active ? "暂停接收新信" : "在此浏览器开通收信";
    action.classList.toggle("primary", !box.active);
    action.classList.toggle("ghost", box.active);
    action.onclick = () => run(async () => {
      if (box.active) return refresh({ pause:box.n });
      // Eviction would lose the only private key while visitors keep sealing letters to it.
      const kept = await navigator.storage?.persist();
      if (!live()) return;
      const recipient = key || await createRecipient();
      if (!live()) return;
      if (!key) await localKey(recipient.n, recipient);
      if (!live()) return;
      await refresh({ enable:recipient.n });
      if (!kept) return "已开通，但浏览器没有同意长期保存密钥。空间不足或久未访问时密钥可能被清除，未读的信将无法打开，请及时读信。";
    });
  }
  run(() => refresh());
}
