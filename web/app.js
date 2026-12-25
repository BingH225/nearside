// Nearside 项目主页、访客聊天和私聊入口。协议见 docs/web-protocol.md。
// ?mock=1 时不连后端，用内置的假数据预览。

import { initHome, safeGet, safeSet, theme } from "./home.js";
import { dialogSession } from "./dialog.js";

const $ = (sel, root = document) => root.querySelector(sel);
const params = new URLSearchParams(location.search);
const MOCK = params.has("mock");

/* ---------------- toast ---------------- */
let toastTimer;
function toast(text) {
  const el = $("#toast");
  el.textContent = text;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 2600);
}

/* ---------------- api ---------------- */
class HttpError extends Error {
  constructor(status, body, retryAfter) {
    super(body?.error?.message || `HTTP ${status}`);
    this.status = status;
    this.code = body?.error?.code;
    this.retryAfter = body?.error?.retry_after ?? retryAfter;
  }
}

// 两个聊天对象：对内 bot 走 /api，分身走 /clone/api（网关转发到分身容器，见 docs/web-protocol.md）。
function makeApi(base) {
  return {
    async request(method, path, body, options) {
      const res = await fetch(base + path, {
        method,
        credentials: "same-origin",
        headers: body ? { "Content-Type": "application/json" } : {},
        body: body ? JSON.stringify(body) : undefined,
        ...options,
      });
      const data = res.status === 204 ? null : await res.json().catch(() => null);
      if (!res.ok) throw new HttpError(res.status, data, res.headers.get("Retry-After"));
      return data;
    },
    me() { return this.request("GET", "/me"); },
    login(password) { return this.request("POST", "/login", { password }); },
    logout() { return this.request("POST", "/logout"); },
    importCard(file) {
      const body = new FormData();
      body.append("card", file);
      return this.request("POST", "/cards", null, { body });
    },
    socket() {
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      return new WebSocket(`${proto}//${location.host}${base}/ws`);
    },
  };
}

const TARGETS = {
  inner: { label: "对内", chat: "#/chat", login: "#/login", api: MOCK ? createMockApi("inner") : makeApi("/api") },
  clone: { label: "分身", chat: "#/clone", login: "#/login/clone", api: MOCK ? createMockApi("clone") : makeApi("/clone/api") },
};
let target = "inner";
const api = () => TARGETS[target].api;

/* ---------------- router ---------------- */
const views = { home: $("#view-home"), login: $("#view-login"), chat: $("#view-chat"), talk: $("#view-talk") };
let route = null;
let navigation = 0;

function routeOf(hash) {
  if (hash === "#/talk") return ["talk", target];
  if (hash.startsWith("#/chat")) return ["chat", "inner"];
  if (hash.startsWith("#/clone")) return ["chat", "clone"];
  if (hash.startsWith("#/login/clone")) return ["login", "clone"];
  if (hash.startsWith("#/login")) return ["login", "inner"];
  return ["home", target];
}

async function navigate() {
  const currentNavigation = ++navigation;
  const hash = location.hash;
  let [next, nextTarget] = routeOf(hash);
  const targetChanged = nextTarget !== target;
  if (next !== "home") clearTimeout(visitorConfigRetry);
  const expired = route === "chat" && !targetChanged && !auth.sessions[target];
  let loginMessage = "";
  if (next === "chat" || (next === "login" && !expired)) {
    const session = await auth.ensure(nextTarget).catch((error) => {
      if (nextTarget === "clone" && error.status !== 401) {
        loginMessage = "连不上分身。还没开启的话，步骤见 docs/clone.md";
      } else if (error.code === "password_required") loginMessage = error.message;
      else if (!(error instanceof HttpError)) toast("连不上服务器");
    });
    if (currentNavigation !== navigation || location.hash !== hash) return;
    if (next === "login" && session && (!session.password || nextTarget === "clone")) {
      next = "chat";
      history.replaceState(null, "", TARGETS[nextTarget].chat);
    } else if (next === "chat" && !session) {
      if (nextTarget === "clone" && !expired) {
        const config = await loadVisitorConfig().catch(() => null);
        if (currentNavigation !== navigation || location.hash !== hash) return;
        if (config?.enabled ?? visitorWasEnabled()) { location.replace("#/talk"); return; }
      }
      next = "login";
      history.replaceState(null, "", TARGETS[nextTarget].login);
    }
  }
  if (route === "chat" && (next !== "chat" || targetChanged)) chat.leave();
  if (route === "talk" && next !== "talk") {
    visitor.stopPolling();
    if ($("#mail").open) $("#mail").close();
  }
  if (targetChanged) { chat.reset(); target = nextTarget; }
  renderTarget();
  if (next !== route || targetChanged || expired) {
    const land = landing.capture();
    for (const [name, el] of Object.entries(views)) el.hidden = name !== next;
    document.body.dataset.route = next;
    $("#login-password").value = "";
    $("#toast").hidden = true;
    route = next;
    land(next);
    if (next === "chat") chat.enter();
    if (next === "talk") visitor.enter();
    if (next === "home") loadVisitorConfig().catch(() => {});
    if (next === "home" && (location.hash === "" || location.hash === "#/")) window.scrollTo({ top: 0 });
  }
  if (next === "login") showLogin(loginMessage);
}

function renderTarget() {
  document.body.dataset.target = target;
  $("#logout").hidden = auth.sessions[target]?.password === false;
  $("#trial-open").hidden = target !== "clone";
  $("#inbox-open").hidden = target !== "clone" || !auth.sessions.clone?.user.visitor_letters || !globalThis.crypto?.subtle;
  $("#draft-open").hidden = target !== "clone";
  $("#login-title").textContent = target === "clone" ? "分身入口" : "私聊入口";
  for (const link of document.querySelectorAll("[data-target-link]")) {
    link.setAttribute("aria-current", String(link.dataset.targetLink === target));
  }
}

/* ---------------- auth ---------------- */
const auth = {
  sessions: {},
  async ensure(kind) {
    return this.sessions[kind] ??= await TARGETS[kind].api.me();
  },
  expire() {
    const session = this.sessions[target];
    if (!session) return;
    this.sessions[target] = null;
    chat.reset();
    if (route !== "chat") return;
    if (session.password) location.hash = TARGETS[target].login;
    else navigate();
  },
};

function showLogin(message) {
  $("#login-field").hidden = $("#login-submit").hidden = !!message;
  $("#login-error").textContent = message;
  $("#login-error").hidden = !message;
  if (!message) $("#login-password").focus({ preventScroll: true });
}

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("#login-password");
  const error = $("#login-error");
  const button = $("#login-submit");
  error.hidden = true;
  button.disabled = true;
  const attempt = navigation;
  try {
    const response = await api().login(input.value);
    if (navigation !== attempt) return;
    auth.sessions[target] = response;
    input.value = "";
    location.hash = TARGETS[target].chat;
  } catch (err) {
    if (attempt !== navigation) return;
    if (err.code === "password_required") return showLogin(err.message);
    error.textContent = err.status === 429 ? "尝试次数太多，稍后再试" : err.status === 401 ? "密码不对" : "登录失败，稍后再试";
    error.hidden = false;
    const form = $("#login-form");
    form.classList.remove("shake"); void form.offsetWidth; form.classList.add("shake");
  } finally {
    button.disabled = false;
  }
});

$("#logout").addEventListener("click", async () => {
  const previous = target;
  try { await api().logout(); } catch { toast("退出失败，请重试"); return; }
  auth.sessions[previous] = null;
  chat.drafts[previous].clear();
  if (previous !== target) return;
  chat.reset();
  location.hash = "#/";
});

const importButton = $("#card-import");
const cardInput = $("#card-file");
importButton.addEventListener("click", () => cardInput.click());
cardInput.addEventListener("change", async () => {
  const file = cardInput.files[0];
  cardInput.value = "";
  if (!file || target !== "inner") return;
  importButton.disabled = true;
  importButton.textContent = "正在导入…";
  try {
    const { card, created, cards } = await TARGETS.inner.api.importCard(file);
    if (target === "inner" && route === "chat" && auth.sessions.inner) {
      chat.handle({ type: "cards", cards });
      toast(`${created ? "已导入" : "已更新"} ${card.name}`);
    }
  } catch (err) {
    if (target === "inner" && route === "chat") {
      if (err.status === 401) auth.expire();
      else toast(err instanceof HttpError ? err.message : "导入失败，稍后再试");
    }
  } finally {
    importButton.disabled = false;
    importButton.textContent = "导入角色卡";
  }
});

/* ---------------- chat ---------------- */
function closePrivateDialogs() {
  for (const selector of ["#trial", "#recall", "#draft", "#mail"]) {
    const dialog = $(selector);
    if (dialog.open) dialog.close();
  }
}

function showLetterCount(count) {
  $("#inbox-count").hidden = !(count > 0);
  $("#inbox-count").textContent = count > 0 ? String(count) : "";
}

const chat = {
  socket: null,
  retries: 0,
  retryTimer: null,
  cards: [],
  canRecall: false,
  active: null,
  messages: new Map(),       // card_id -> Message[]
  hasMore: new Map(),
  pending: new Map(),        // client_id -> {card_id, text}
  drafts: { inner: new Map(), clone: new Map() }, // 仅当前页面存活期间，按聊天对象和角色隔离
  switching: false,
  typing: false,
  stick: true,

  enter() {
    this.connect();
    autosize();
    if (this.stick) scrollToEnd();
    if (!matchMedia("(pointer: coarse)").matches) input.focus({ preventScroll: true });
  },
  leave() {
    closePrivateDialogs();
    closeDrawer();
    clearTimeout(this.retryTimer);
  },
  selectCard(id) {
    this.switching = false;
    if (this.active !== id) {
      closePrivateDialogs();
      this.active = id;
      this.stick = true;
      $("#jump").hidden = true;
      input.value = this.drafts[target].get(id) || "";
      setTyping(false);
      renderMessages();
    }
    autosize();
  },
  reset() {
    closePrivateDialogs();
    const socket = this.socket;
    this.socket = null;
    socket?.close();
    clearTimeout(this.retryTimer);
    this.cards = []; this.canRecall = false; this.active = null; this.messages.clear(); this.pending.clear(); this.hasMore.clear();
    this.switching = false;
    this.stick = true;
    input.value = "";
    $("#persona-list").textContent = "";
    $("#msg-stream").textContent = "";
    rendered.delete($("#msg-stream"));
    $("#load-more").hidden = $("#jump").hidden = true;
    setTyping(false);
    renderHead();
    autosize();
  },

  connect() {
    if (this.socket && this.socket.readyState <= 1) return;
    setStatus("connecting");
    const ws = api().socket();
    this.socket = ws;
    ws.onopen = () => { this.retries = 0; };
    ws.onmessage = (event) => {
      if (this.socket !== ws) return;
      let frame;
      try { frame = JSON.parse(event.data); } catch { return; }
      this.handle(frame);
    };
    ws.onclose = (event) => {
      if (this.socket !== ws) return;
      this.socket = null;
      setTyping(false);
      if (event.code === 4401) {
        if (auth.sessions[target]?.password) this.drafts[target].clear();
        auth.expire();
        return;
      }
      this.switching = false;
      autosize();
      setStatus("offline");
      if (route !== "chat") return;
      const delay = Math.min(30000, 1000 * 2 ** this.retries++);
      this.retryTimer = setTimeout(() => this.connect(), delay);
    };
  },

  send(frame) {
    if (this.socket?.readyState === 1) { this.socket.send(JSON.stringify(frame)); return true; }
    return false;
  },

  handle(frame) {
    switch (frame.type) {
      case "ready": {
        showLetterCount(frame.letter_count);
        this.cards = frame.cards || [];
        this.canRecall = target === "inner" && frame.can_recall === true;
        this.selectCard(frame.active_card || this.cards[0]?.id || null);
        setStatus(frame.bot_online === false ? "bot-offline" : "online");
        renderPersonas();
        renderHead();
        this.send({ type: "history", card_id: this.active });
        for (const [client_id, info] of this.pending) {
          if (info.card_id === this.active) this.send({ type: "send", client_id, text: info.text });
        }
        break;
      }
      case "letters": {
        if (target === "clone") showLetterCount(frame.count);
        break;
      }
      case "cards": {
        this.cards = frame.cards;
        renderPersonas();
        renderHead();
        break;
      }
      case "history": {
        const list = this.messages.get(frame.card_id) || [];
        const known = new Set(list.map((m) => m.id));
        const older = (frame.messages || []).filter((m) => !known.has(m.id));
        const merged = [...older, ...list].sort((a, b) => a.ts - b.ts);
        this.messages.set(frame.card_id, merged);
        this.hasMore.set(frame.card_id, !!frame.has_more);
        if (frame.card_id === this.active) renderMessages({ keepPosition: list.length > 0 });
        break;
      }
      case "message": {
        const m = frame;
        const list = this.messages.get(m.card_id) || [];
        if (!list.some((x) => x.id === m.id)) {
          // 回显自己的消息时替换掉对应的待发条目
          if (m.role === "user" && m.client_id) removePending(list, m.client_id);
          list.push(pick(m));
          list.sort((a, b) => a.ts - b.ts);
          this.messages.set(m.card_id, list);
        }
        if (m.card_id === this.active) {
          if (m.role === "bot") setTyping(false);
          renderMessages({ live: true });
        } else if (m.role === "bot") {
          markUnread(m.card_id);
        }
        break;
      }
      case "ack": {
        const info = this.pending.get(frame.client_id);
        this.pending.delete(frame.client_id);
        if (!info) break;
        const list = this.messages.get(info.card_id) || [];
        const item = list.find((x) => x.client_id === frame.client_id);
        if (item && list.some((m) => m.id === frame.id)) removePending(list, frame.client_id);
        else if (item) { item.id = frame.id; item.ts = frame.ts; item.state = "sent"; }
        if (info.card_id === this.active) renderMessages();
        break;
      }
      case "typing": {
        if (frame.card_id === this.active) setTyping(!!frame.on);
        break;
      }
      case "card_switched": {
        if (!this.cards.some((card) => card.id === frame.active_card)) {
          this.socket?.close();
          break;
        }
        this.selectCard(frame.active_card);
        renderPersonas(); renderHead();
        this.send({ type: "history", card_id: this.active });
        break;
      }
      case "status": setStatus(frame.bot_online === false ? "bot-offline" : "online"); break;
      case "error": {
        if (!frame.client_id) {
          this.switching = false;
          autosize();
        }
        if (frame.client_id) {
          const info = this.pending.get(frame.client_id);
          this.pending.delete(frame.client_id);
          const list = info ? this.messages.get(info.card_id) || [] : [];
          const item = list.find((x) => x.client_id === frame.client_id);
          if (item) item.state = "failed";
          renderMessages();
        }
        if (route === "chat") toast(frame.message || "出错了");
        break;
      }
      case "pong": break;
    }
  },

  submit(text) {
    const value = text.trim();
    if (!value || !this.active || this.switching) return;
    const client_id = crypto.randomUUID ? crypto.randomUUID() : String(Date.now() + Math.random());
    const list = this.messages.get(this.active) || [];
    list.push({ id: `local-${client_id}`, client_id, card_id: this.active, role: "user", text: value, ts: Math.floor(Date.now() / 1000), state: "pending" });
    this.messages.set(this.active, list);
    this.pending.set(client_id, { card_id: this.active, text: value });
    this.stick = true;
    renderMessages({ live: true });
    const sent = this.send({ type: "send", client_id, text: value });
    if (!sent) {
      this.handle({ type: "error", client_id, message: "还没连上，稍后重试" });
    }
  },

  retry(client_id) {
    const list = this.messages.get(this.active) || [];
    const item = list.find((x) => x.client_id === client_id);
    if (!item || this.switching) return;
    removePending(list, client_id);
    this.submit(item.text);
  },
};

function pick(m) { return { id: m.id, card_id: m.card_id, role: m.role, text: m.text, ts: m.ts, client_id: m.client_id }; }
function removePending(list, client_id) {
  const index = list.findIndex((x) => x.client_id === client_id && x.state);
  if (index >= 0) list.splice(index, 1);
}

/* ---------------- chat rendering ---------------- */
function hueOf(id = "") {
  let h = 0;
  for (const ch of id) h = (h * 31 + ch.codePointAt(0)) % 360;
  return h;
}
function paintAvatar(el, card) {
  el.style.setProperty("--h", hueOf(card?.id));
  el.textContent = "";
  if (card?.avatar) {
    const img = document.createElement("img");
    img.src = card.avatar; img.alt = "";
    el.append(img);
  } else {
    el.textContent = (card?.name || "?").trim().slice(0, 1).toUpperCase();
  }
}
const currentCard = () => chat.cards.find((c) => c.id === chat.active);

function renderPersonas() {
  const list = $("#persona-list");
  list.textContent = "";
  for (const card of chat.cards) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "persona";
    btn.setAttribute("aria-current", String(card.id === chat.active));
    const avatar = document.createElement("div");
    avatar.className = "avatar";
    paintAvatar(avatar, card);
    const text = document.createElement("div");
    const name = document.createElement("div");
    name.className = "persona-name"; name.textContent = card.name;
    const sub = document.createElement("div");
    sub.className = "persona-sub"; sub.textContent = card.subtitle || "";
    text.append(name, sub);
    btn.append(avatar, text);
    btn.addEventListener("click", () => {
      closeDrawer();
      if (card.id === chat.active || chat.switching) return;
      chat.switching = chat.send({ type: "switch_card", card_id: card.id });
      if (!chat.switching) toast("连接中断，暂时无法切换");
      autosize();
    });
    li.append(btn);
    list.append(li);
  }
}

function renderHead() {
  const card = currentCard();
  paintAvatar($("#typing-avatar"), card);
  $("#head-name").textContent = card?.name || "…";
  updateSub();
}

let status = "connecting";
function setStatus(next) {
  status = next;
  const pill = $("#service-status");
  pill.classList.toggle("ok", next === "online");
  pill.classList.toggle("bad", next === "offline" || next === "bot-offline");
  pill.lastElementChild.textContent = { connecting: "连接中", online: "已连接", offline: "已断开", "bot-offline": "bot 离线" }[next];
  updateSub();
}
function updateSub() {
  const sub = $("#head-sub");
  sub.classList.toggle("typing-on", chat.typing);
  sub.textContent = chat.typing ? "正在输入…" : ({ connecting: "连接中", online: TARGETS[target].label + " · 私人对话", offline: "重新连接中…", "bot-offline": "暂时不在" }[status]);
}
function setTyping(on) {
  chat.typing = on;
  $("#typing").hidden = !on;
  updateSub();
  if (on && chat.stick) scrollToEnd();
}
function markUnread(cardId) {
  const index = chat.cards.findIndex((c) => c.id === cardId);
  const btn = $("#persona-list").children[index]?.querySelector(".persona-sub");
  if (btn) btn.textContent = "有新消息";
}

const timeFmt = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit" });
const dateFmt = new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "long", day: "numeric", weekday: "short" });
function dayLabel(ts) {
  const d = new Date(ts * 1000);
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const diff = Math.round((today - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 86400000);
  if (diff === 0) return "今天";
  if (diff === 1) return "昨天";
  return dateFmt.format(d);
}

function renderMessages({ keepPosition = false, live = false } = {}) {
  const box = $("#messages");
  const stream = $("#msg-stream");
  const prevHeight = keepPosition ? box.scrollHeight : 0;
  const prevTop = keepPosition ? box.scrollTop : 0;
  const list = chat.messages.get(chat.active) || [];
  const card = currentCard();
  $("#load-more").hidden = !chat.hasMore.get(chat.active);

  if (!list.length) {
    stream.textContent = "";
    rendered.delete(stream);
    const empty = document.createElement("div");
    empty.className = "empty";
    const av = document.createElement("div");
    av.className = "avatar"; paintAvatar(av, card);
    const p = document.createElement("p");
    p.textContent = card ? `和 ${card.name} 说点什么吧` : "还没有消息";
    empty.append(av, p);
    stream.append(empty);
    return;
  }

  updateBubbles(stream, list, card, live, (id) => chat.retry(id));
  if (keepPosition && !chat.stick) box.scrollTop = prevTop + (box.scrollHeight - prevHeight);
  else if (chat.stick) scrollToEnd(live);
}

const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const rendered = new WeakMap();

// 以消息标识复用已挂载的行。ack 到达只更新状态和时间，不让历史气泡重新入场或重复朗读。
function updateBubbles(stream, list, card, live, onRetry) {
  const previous = rendered.get(stream);
  const owner = JSON.stringify([card?.id, card?.name, card?.avatar]);
  const old = previous?.owner === owner ? previous.nodes : new Map();
  const nodes = new Map();
  const days = list.map((m) => dayLabel(m.ts));
  let lastDay;
  list.forEach((m, i) => {
    const day = days[i];
    if (day !== lastDay) {
      const key = "day:" + day;
      const sep = old.get(key) || document.createElement("div");
      sep.className = "day";
      if (sep.textContent !== day) sep.textContent = day;
      nodes.set(key, sep);
      lastDay = day;
    }
    const grouped = (j) => list[j]?.role === m.role && Math.abs(m.ts - list[j].ts) < 300 && days[j] === day;
    const key = m.role === "user" && m.client_id ? "client:" + m.client_id : "id:" + m.id;
    let row = old.get(key);
    const fresh = !row;
    if (!row || (row.dataset.state === "failed") !== (m.state === "failed")) {
      row ??= document.createElement("div");
      row.textContent = "";

      const bubble = document.createElement("div");
      bubble.className = "bubble";
      bubble.textContent = m.text;
      const time = document.createElement("span");
      time.className = "time";
      time.textContent = timeFmt.format(new Date(m.ts * 1000));
      if (m.role === "bot") {
        const av = document.createElement("div");
        av.className = "avatar sm";
        paintAvatar(av, card);
        row.append(av, bubble, time);
      } else if (m.state === "failed") {
        const retry = document.createElement("button");
        retry.type = "button"; retry.className = "retry"; retry.textContent = "重发";
        retry.addEventListener("click", () => onRetry(m.client_id));
        row.append(retry, bubble);
      } else row.append(time, bubble);
    }
    if (!fresh && m.state !== "failed" && row.dataset.ts !== String(m.ts)) {
      const time = m.role === "bot" ? row.lastElementChild : row.children[0];
      if (time) time.textContent = timeFmt.format(new Date(m.ts * 1000));
    }
    // 超时后重新拉取历史时，同一 client_id 可能带回服务端最终保存的文本。
    if (!fresh && row.children[1].textContent !== m.text) row.children[1].textContent = m.text;
    row.dataset.ts = String(m.ts);
    row.dataset.state = m.state || "";
    const side = m.role === "user" ? "me" : "bot";
    const classes = ["row", side, !grouped(i - 1) && "head", !grouped(i + 1) && "tail", m.state].filter(Boolean).join(" ");
    if (row.className !== classes) row.className = classes;
    nodes.set(key, row);
    if (fresh && live && !reducedMotion.matches) {
      row.animate?.([
        { opacity: 0, transform: `translate(${side === "me" ? 6 : -6}px, 9px) scale(.96)` },
        { opacity: 1, transform: "none" },
      ], { duration: 275, easing: "cubic-bezier(.18,.8,.25,1)" });
    }
  });

  if (!old.size || !nodes.size) stream.textContent = "";
  else for (const [key, node] of old) if (!nodes.has(key)) node.remove();
  let index = 0;
  for (const node of nodes.values()) {
    const current = stream.children[index++];
    if (!current) stream.append(node);
    else if (current !== node) stream.insertBefore(node, current);
  }
  rendered.set(stream, { owner, nodes });
}

function follow(box, state, live = false) {
  requestAnimationFrame(() => {
    if (!state.stick || !box.clientHeight) return;
    const distance = box.scrollHeight - box.scrollTop - box.clientHeight;
    // 移动整个消息流会增大 scrollHeight，导致到达底部后误判为上翻。
    const smooth = live && !reducedMotion.matches && distance > 0 && distance < 160;
    box.scrollTo({ top: box.scrollHeight, behavior: smooth ? "smooth" : "instant" });
  });
}

function scrollToEnd(live) { follow($("#messages"), chat, live); }

function watchScroll(box, jump, state) {
  function update() {
    if (!box.clientHeight) return;
    state.stick = box.scrollHeight - box.scrollTop - box.clientHeight < 46;
    jump.hidden = state.stick;
  }
  box.addEventListener("scroll", update);
  box.addEventListener("scrollend", update);
  jump.addEventListener("click", () => {
    box.scrollTo({ top: box.scrollHeight, behavior: reducedMotion.matches ? "instant" : "smooth" });
  });
  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => {
      jump.style.bottom = (box.parentElement.clientHeight - box.offsetTop - box.clientHeight + 10) + "px";
      if (state.stick) box.scrollTop = box.scrollHeight;
      update();
    }).observe(box);
  }
}

$("#load-more").addEventListener("click", () => {
  const first = (chat.messages.get(chat.active) || []).find((m) => !String(m.id).startsWith("local-"));
  chat.stick = false;
  chat.send({ type: "history", card_id: chat.active, before: first?.id });
});

/* composer */
const input = $("#input");
const sendBtn = $("#send");
function resizeComposer(field) {
  field.style.height = "auto";
  field.style.height = Math.min(field.scrollHeight, 160) + "px";
  field.style.overflowY = field.scrollHeight > field.clientHeight ? "auto" : "hidden";
}
function autosize() {
  resizeComposer(input);
  input.readOnly = !chat.active || chat.switching;
  sendBtn.disabled = !input.value.trim() || input.readOnly;
  $("#recall-open").hidden = !chat.canRecall || sendBtn.disabled || input.value.trim().startsWith("/") ||
    Array.from(input.value.trim()).length > 640;
}
input.addEventListener("input", () => {
  if (chat.active) chat.drafts[target].set(chat.active, input.value);
  autosize();
});

function sendOnEnter(event, form) {
  const coarse = matchMedia("(pointer: coarse)").matches;
  // Safari 的候选词确认键有时只带 229，触屏键盘保留换行。
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229 && !coarse) {
    event.preventDefault();
    form.requestSubmit();
  }
}
input.addEventListener("keydown", (event) => sendOnEnter(event, $("#composer")));
$("#composer").addEventListener("submit", (event) => {
  event.preventDefault();
  if (sendBtn.disabled) return;
  chat.submit(input.value);
  chat.drafts[target].delete(chat.active);
  input.value = "";
  autosize();
  input.focus({ preventScroll: true });
});

/* drawer (mobile) */
function openDrawer() {
  $("#personas").classList.add("open");
  $("#scrim").hidden = false;
  $("#personas-open").setAttribute("aria-expanded", "true");
  $("#private-room").inert = true;
  $("#personas-close").focus();
}
function closeDrawer() {
  if ($("#scrim").hidden) return;
  $("#personas").classList.remove("open");
  $("#scrim").hidden = true;
  $("#private-room").inert = false;
  $("#personas-open").setAttribute("aria-expanded", "false");
  $("#personas-open").focus({ preventScroll: true });
}
addEventListener("keydown", (event) => { if (event.key === "Escape" && !event.isComposing) closeDrawer(); });
matchMedia("(max-width: 760px)").addEventListener?.("change", closeDrawer);
$("#personas-open").addEventListener("click", openDrawer);
$("#personas-close").addEventListener("click", closeDrawer);
$("#scrim").addEventListener("click", closeDrawer);

function privateRequest(kind) {
  return async (method, path, body, signal) => {
    try {
      return await TARGETS[kind].api.request(method, path, body, { signal, cache: "no-store" });
    } catch (error) {
      if (error.status === 401 && !signal.aborted && target === kind) auth.expire();
      throw error;
    }
  };
}

$("#inbox-open").addEventListener("click", async () => {
  const nav = navigation;
  try {
    const { openInbox } = await import("./mail.js");
    if (nav === navigation && route === "chat" && target === "clone" && !$("#mail").open) {
      closeDrawer();
      openInbox($("#mail"), privateRequest("clone"), showLetterCount);
    }
  } catch {
    toast("暂时无法打开访客来信");
  }
});

$("#draft-open").addEventListener("click", async () => {
  try {
    const { openDrafts } = await import("./drafts.js");
    if (route === "chat" && target === "clone" && !$("#draft").open) {
      openDrafts($("#draft"), MOCK, privateRequest("clone"));
    }
  } catch {
    toast("草稿打开失败，请刷新重试");
  }
});

async function innerSheet(id, path, load, extra) {
  const card = chat.active;
  try {
    const open = await load();
    if (target !== "inner" || route !== "chat" || !card || card !== chat.active || $(id).open) return;
    const send = privateRequest("inner");
    open($(id), $("#head-name").textContent, MOCK, (sheet, signal) =>
      send("POST", path, { ...sheet, card_id: card }, signal), extra);
  } catch {
    toast("打开失败，请刷新重试");
  }
}
$("#recall-open").addEventListener("click", () =>
  innerSheet("#recall", "/recall", async () => (await import("./recall.js")).openRecall, input.value.trim()));

/* Private two-round comparison. The current answer stays in this dialog. */
const trial = $("#trial");
const scenes = [
  ["你那组照片还没修完吧？先给我一个人看看行吗？", "还是那组没修完的照片。我想挑一张放在社团主页，可以吗？"],
  ["我今天讲砸了，能不能帮我找找哪儿出了问题？", "我今天讲砸了，现在不想复盘，只想找你说说。"],
  ["新做的页面只有我自己看过。你直接说，第一眼觉得怎么样？", "刚才那页已经发到大群了，有人当众问你觉得怎么样。"],
  ["这次比赛拿了第二，我又差一点。", "这次比赛拿了第二，比我想的好多了！"],
];
const trialScene = $("#trial-scene"), trialMine = $("#trial-mine"), trialStatus = $("#trial-status");
const trialOptions = $("#trial-options"), trialNext = $("#trial-next"), trialForm = $("#trial-form");
let sceneIndex = 0, example = null, trialRequest = null;

function startTrial(sample = null) {
  example = sample;
  $("#trial-step").textContent = (MOCK ? "演示 · " : "") + (sample ? "02 · 改变一个条件" : "01 · 独立作答");
  $("#trial-title").textContent = sample ? "这次你会怎么回？" : "你会怎么回？";
  $("#trial-hint").textContent = sample
    ? "可改写来信。分身会答两次，其中一次参考你上题的来信和回复。本题答案仍留在这里。"
    : "可以换成你自己的情境。分身根据角色和共享画像试答，看不到你的回答。";
  $("#trial-submit").textContent = sample ? "生成两种回复" : "揭晓分身回答";
  $("#trial-change").hidden = !!sample;
  $("#trial-change").disabled = !!sample;
  trialScene.value = scenes[sceneIndex][sample ? 1 : 0];
  if (sample && sample.scene !== scenes[sceneIndex][0]) trialScene.value = "";
  trialScene.placeholder = "保留上题的情境，换掉一个关键条件。";
  trialMine.value = trialStatus.textContent = trialOptions.textContent = "";
  trialForm.hidden = false;
  $("#trial-result").hidden = true;
  trial.scrollTop = 0;
  if (trial.open) (trialScene.value ? trialMine : trialScene).focus();
}

function showTrial(replies) {
  const paired = replies.length === 2;
  const order = paired && Math.random() < .5 ? [1, 0] : replies.map((_, i) => i);
  trialForm.hidden = true;
  $("#trial-result").hidden = false;
  $("#trial-title").textContent = paired ? "选一句更像你的" : "你们想得一样吗？";
  $("#trial-prompt").textContent = trialScene.value;
  $("#trial-answer").textContent = trialMine.value;
  trialNext.textContent = paired ? "再试一组" : "用我的回答做对照";
  trialStatus.textContent = paired ? "选完再揭晓哪一句参考了你。" : "下一题会把这次的来信和你的回复作为示范发给分身。";
  const render = (choice) => {
    const blind = paired && choice === undefined;
    $("#trial-choices").hidden = !blind;
    trialNext.hidden = blind;
    trialOptions.textContent = "";
    order.forEach((index, position) => {
      const option = document.createElement(blind ? "button" : "div");
      const label = document.createElement("span"), reply = document.createElement("strong");
      const source = index ? "参考了上题" : "独立作答";
      label.textContent = paired ? (position ? "B" : "A") + (blind ? " · 选这句" : " · " + source) : "分身回复";
      reply.textContent = replies[index];
      if (index === choice) {
        option.className = "chosen";
        label.textContent += " · 你的选择";
      }
      if (blind) option.onclick = () => render(index);
      option.append(label, reply);
      trialOptions.append(option);
    });
    if (paired && !blind) {
      $("#trial-title").textContent = "示范有帮助吗？";
      trialStatus.textContent = ["这次独立作答更像你。", "这次参考你的回答后更像你。", "你觉得两种回答差不多。", "这两种回答都不像你。"][choice];
      trialNext.focus();
    }
    trial.scrollTop = 0;
  };
  $("#trial-tie").onclick = () => render(2);
  $("#trial-neither").onclick = () => render(3);
  render();
}

$("#trial-open").addEventListener("click", () => {
  if (route !== "chat" || target !== "clone" || trial.open) return;
  dialogSession(trial).signal.addEventListener("abort", clearTrial, { once: true });
  startTrial();
  trial.showModal();
});
$("#trial-close").addEventListener("click", () => trial.close());
function clearTrial() {
  trialRequest?.abort();
  trialRequest = example = null;
  trialScene.value = trialMine.value = trialStatus.textContent = trialOptions.textContent = "";
  $("#trial-prompt").textContent = $("#trial-answer").textContent = "";
  $("#trial-neither").onclick = $("#trial-tie").onclick = null;
  for (const field of trialForm.elements) field.disabled = false;
}
$("#trial-change").addEventListener("click", () => {
  sceneIndex = (sceneIndex + 1) % scenes.length;
  trialScene.value = scenes[sceneIndex][0];
  trialMine.value = "";
});
trialNext.addEventListener("click", () => {
  if (example) {
    sceneIndex = (sceneIndex + 1) % scenes.length;
    startTrial();
  } else startTrial({ scene: trialScene.value.trim(), reply: trialMine.value.trim() });
});
trialForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const scene = trialScene.value.trim();
  if (trialRequest || !trial.open || target !== "clone" || route !== "chat") return;
  if (!scene || !trialMine.value.trim()) { trialStatus.textContent = "先写下来信和你的回答。"; return; }
  const request = trialRequest = new AbortController();
  for (const field of trialForm.elements) field.disabled = true;
  trialStatus.textContent = "分身正在独立试答…";
  try {
    const body = example ? { scene, example } : { scene };
    const data = await privateRequest("clone")("POST", "/rehearse", body, request.signal);
    if (trial.open && request === trialRequest) showTrial(data.replies);
  } catch (error) {
    if (request !== trialRequest) return;
    trialStatus.textContent = error instanceof HttpError ? error.message : "试答失败，请稍后重试。";
  } finally {
    if (request === trialRequest) {
      trialRequest = null;
      for (const field of trialForm.elements) field.disabled = false;
    }
  }
});

/* ---------------- visitor chat ---------------- */
const visitorApi = makeApi("/clone/api/visitor");
const requestVisitor = MOCK ? createMockVisitor(params.get("mock_visitor")) : async (method, path, body) => {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), path === "/messages" ? 90000 : 15000);
  try {
    const data = await visitorApi.request(method, path, body, { signal: controller.signal, cache: "no-store" });
    if (!data) throw new Error("访客接口没有返回 JSON");
    return data;
  } finally {
    clearTimeout(timeout);
  }
};

const VISITOR_ENABLED = "visitor-enabled";
function visitorWasEnabled() { return safeGet(VISITOR_ENABLED) === "1"; }

let visitorConfigRequest, visitorConfigRetry;
function loadVisitorConfig() {
  visitorConfigRequest ??= requestVisitor("GET", "/config").then((config) => {
    if (!MOCK) safeSet(VISITOR_ENABLED, config.enabled ? "1" : null);
    landing.access(config.enabled === true);
    return config;
  }).catch((error) => {
    if (error.status === 404) safeSet(VISITOR_ENABLED, null);
    const retryable = visitorWasEnabled();
    landing.access(retryable ? null : false);
    if (retryable && routeOf(location.hash)[0] === "home") {
      visitorConfigRetry = setTimeout(() => loadVisitorConfig().catch(() => {}), 5000);
    }
    throw error;
  }).finally(() => { visitorConfigRequest = null; });
  return visitorConfigRequest;
}

let turnstileScript;
function loadTurnstile() {
  if (globalThis.turnstile) return Promise.resolve(globalThis.turnstile);
  turnstileScript ??= new Promise((resolve, reject) => {
    const script = document.createElement("script");
    const timeout = setTimeout(fail, 15000);
    function fail() {
      clearTimeout(timeout);
      script.remove();
      reject(new Error("Turnstile 加载失败"));
    }
    script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    script.async = true;
    script.onload = () => {
      if (!globalThis.turnstile) { fail(); return; }
      globalThis.turnstile.ready(() => {
        clearTimeout(timeout);
        resolve(globalThis.turnstile);
      });
    };
    script.onerror = fail;
    document.head.append(script);
  }).catch((error) => {
    turnstileScript = null;
    throw error;
  });
  return turnstileScript;
}

const visitorErrors = {
  invalid_message: "消息为空或超出长度限制。",
  no_session: "访客会话已断开，请重新连接。",
  session_expired: "访客会话已过期，请重新连接。",
  turnstile_failed: "人机验证失败，请重试。",
  forbidden_origin: "当前站点无法发送请求。",
  rate_limited: "发送太快，请稍后重试。",
  session_limit: "本次聊天的消息额度已用完。",
  ip_session_limit: "今天可创建的访客会话已用完。",
  daily_budget_exhausted: "今天的访客消息额度已用完，明天再来吧。",
  reply_failed: "消息已接收，但这次未能生成回复。",
  busy: "分身正忙，请稍后重试。",
  visitors_disabled: "访客聊天暂未开放。",
};

const visitorInput = $("#visitor-input");
const visitorForm = $("#visitor-composer");
const visitor = {
  config: null,
  sessionId: null,
  stick: true,
  remaining: null,
  messages: [],
  pending: null,
  lastAttempt: null,
  ready: false,
  busy: false,
  blocked: false,
  notice: "",
  reconnect: false,
  retryAt: 0,
  retryTimer: null,

  async enter() {
    if (this.busy) return;
    this.stopPolling();
    this.ready = false;
    this.busy = true;
    this.blocked = false;
    this.reconnect = false;
    this.notice = "正在连接…";
    this.updateControls();
    try {
      this.config = await loadVisitorConfig();
      if (!this.config.enabled) throw new HttpError(503, { error: { code: "visitors_disabled" } });
      $("#visitor-name").textContent = this.config.display_name || "访客聊天";
      await this.openSession();
      this.notice = "";
      await this.withSession(() => this.readHistory());
      this.ready = true;
    } catch (error) {
      this.ready = false;
      this.showError(error);
    } finally {
      this.busy = false;
      this.renderMessages();
      this.updateControls();
    }
  },

  card() { return { id: "visitor", name: this.config?.display_name || "分身" }; },

  async openSession() {
    let session;
    try {
      session = await requestVisitor("POST", "/session", {});
    } catch (error) {
      if (error.code !== "turnstile_failed" || !this.config.turnstile.enabled) throw error;
      session = await this.verify();
    }
    if (session.visitor_id !== this.sessionId) {
      this.sessionId = session.visitor_id;
      this.messages = [];
      this.retryAt = 0;
      clearTimeout(this.retryTimer);
      this.renderMessages();
    }
    this.remaining = session.remaining;
    this.letter = session.letter;
  },

  async verify() {
    const container = $("#visitor-challenge");
    this.notice = "正在加载人机验证…";
    this.updateControls();
    const turnstile = await loadTurnstile().catch(() => {
      throw new HttpError(403, { error: { code: "turnstile_failed" } });
    });
    for (let attempt = 0; attempt < 2; attempt++) {
      this.notice = attempt ? visitorErrors.turnstile_failed : "请完成人机验证。";
      container.hidden = false;
      this.updateControls();
      let widget;
      try {
        const token = await new Promise((resolve, reject) => {
          widget = turnstile.render(container, {
            sitekey: this.config.turnstile.site_key,
            theme: theme.effective(),
            size: container.clientWidth < 300 ? "compact" : "flexible",
            callback: resolve,
            "error-callback": () => {
              reject(new HttpError(403, { error: { code: "turnstile_failed" } }));
              return true;
            },
          });
        });
        this.notice = "正在验证…";
        this.updateControls();
        return await requestVisitor("POST", "/session", { token });
      } catch (error) {
        if (error.code !== "turnstile_failed" || attempt === 1) throw error;
      } finally {
        if (widget != null) turnstile.remove(widget);
        container.hidden = true;
      }
    }
  },

  pollVersion: 0,
  stopPolling() {
    this.pollVersion++;
    clearTimeout(this.pollTimer);
    $("#visitor-typing").hidden = true;
  },

  followReply(data) {
    this.stopPolling();
    if (route !== "talk") return;
    $("#visitor-typing").hidden = !data.typing;
    if (data.typing) this.scrollToEnd();
    if (data.failed) this.notice = visitorErrors.reply_failed;
    if (!data.pending) return;
    const version = this.pollVersion;
    this.pollTimer = setTimeout(async () => {
      try {
        const update = await requestVisitor("GET", "/history");
        if (version !== this.pollVersion) return;
        const changed = this.messages.length !== update.messages.length;
        this.messages = update.messages;
        this.remaining = update.remaining;
        this.followReply(update);
        if (changed) this.renderMessages(true);
      } catch (error) {
        if (version !== this.pollVersion) return;
        this.stopPolling();
        this.showError(error);
        this.reconnect = true;
      }
      this.updateControls();
    }, 850);
  },

  async readHistory(follow = true) {
    const data = await requestVisitor("GET", "/history");
    if (follow && this.config.async_replies) this.followReply(data);
    this.messages = data.messages;
    this.remaining = data.remaining;
  },

  async withSession(action, refreshHistory = false) {
    try {
      return await action();
    } catch (error) {
      if (error.status !== 401) throw error;
      this.ready = false;
      this.notice = "正在恢复访客会话…";
      this.updateControls();
      await this.openSession();
      if (refreshHistory) await this.readHistory(false);
      this.ready = true;
      this.notice = "";
      this.updateControls();
      return action();
    }
  },

  async submit() {
    const value = visitorInput.value.trim();
    if ($("#visitor-send").disabled || !value || [...value].length > this.config.max_message_chars) return;
    const client_id = this.lastAttempt?.text === value
      ? this.lastAttempt.client_id
      : globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    const message = { id: `local-${client_id}`, client_id, role: "user", text: value, ts: Math.floor(Date.now() / 1000) };
    this.lastAttempt = this.pending = message;
    this.stopPolling();
    this.stick = true;
    visitorInput.value = "";
    resizeComposer(visitorInput);
    this.busy = true;
    this.notice = "";
    this.renderMessages(true);
    this.updateControls();
    try {
      const data = await this.withSession(async () => {
        $("#visitor-typing").hidden = !!this.config.async_replies;
        this.scrollToEnd();
        try {
          return await requestVisitor("POST", "/messages", { client_id, text: value });
        } finally {
          $("#visitor-typing").hidden = true;
        }
      }, true);
      if (!this.messages.some((item) => item.client_id === client_id)) this.messages.push(message);
      if (data.reply && !this.messages.some((item) => item.id === data.reply.id)) this.messages.push(data.reply);
      if ("pending" in data) this.followReply(data);
      this.remaining = data.remaining;
      this.clearDraft();
    } catch (error) {
      if (error.code === "reply_failed") {
        this.clearDraft();
        this.remaining = Math.max(0, this.remaining - 1);
        try {
          await this.withSession(() => this.readHistory());
        } catch (historyError) {
          this.showError(historyError);
          this.notice = `${visitorErrors.reply_failed} ${this.notice}`;
          return;
        }
      } else {
        // 插话失败仍要收取上一轮的异步回复；请求超时也可能已被服务端接收。
        if (this.config.async_replies && this.ready) {
          try { await this.readHistory(); } catch { this.stopPolling(); }
        }
        if (this.messages.some((item) => item.client_id === client_id)) {
          this.clearDraft();
          return;
        }
        visitorInput.value = value;
        resizeComposer(visitorInput);
      }
      this.showError(error);
    } finally {
      this.pending = null;
      this.busy = false;
      this.renderMessages(true);
      this.updateControls();
      if (route === "talk" && !visitorInput.disabled && document.activeElement === document.body
        && !matchMedia("(pointer: coarse)").matches) visitorInput.focus({ preventScroll: true });
    }
  },

  clearDraft() {
    this.lastAttempt = null;
    visitorInput.value = "";
    resizeComposer(visitorInput);
  },

  showError(error) {
    this.notice = visitorErrors[error.code] ?? (error.status === 503 ? "服务暂不可用，请稍后重试。" : "连接失败，请重试。");
    if (error.status === 401) this.ready = false;
    if (error.code === "invalid_message") this.lastAttempt = null;
    if (error.code === "session_limit") this.remaining = 0;
    if (["daily_budget_exhausted", "ip_session_limit", "visitors_disabled", "forbidden_origin"].includes(error.code)) {
      this.blocked = true;
    }
    if (error.code === "visitors_disabled") {
      this.ready = false;
      this.messages = [];
      this.remaining = null;
      landing.access(false);
    }
    this.reconnect = !this.ready && !this.blocked;
    if (error.code === "rate_limited") {
      const seconds = Number(error.retryAfter);
      if (Number.isFinite(seconds) && seconds > 0) {
        this.notice = "";
        this.retryAt = Date.now() + seconds * 1000;
        this.tickCooldown();
      }
    }
  },

  tickCooldown() {
    clearTimeout(this.retryTimer);
    this.updateControls();
    const remaining = this.retryAt - Date.now();
    if (remaining > 0) this.retryTimer = setTimeout(() => this.tickCooldown(), Math.min(1000, remaining));
  },

  updateControls() {
    const seconds = Math.max(0, Math.ceil((this.retryAt - Date.now()) / 1000));
    const notice = $("#visitor-notice");
    const label = seconds
      ? `发送太快，请在 ${seconds} 秒后重试。`
      : this.notice || (this.remaining === 0 ? visitorErrors.session_limit : "");
    if (notice.textContent !== label) notice.textContent = label;
    notice.hidden = !label;
    const quota = this.remaining == null ? "" : `剩余 ${this.remaining} 条`;
    if ($("#visitor-remaining").textContent !== quota) $("#visitor-remaining").textContent = quota;
    $("#visitor-connect").hidden = !this.reconnect;
    visitorForm.hidden = !this.ready && !this.pending;
    visitorInput.disabled = !this.ready || this.busy || this.blocked || this.remaining === 0;
    const letter = $("#letter-open");
    letter.hidden = !this.ready || !this.letter || !globalThis.crypto?.subtle;
    letter.disabled = this.busy || (this.letter?.state === "open" && (this.remaining === 0 || this.blocked || seconds > 0));
    letter.textContent = this.letter?.state === "open" ? "给本人" : "我的信";
    $("#visitor-send").disabled = visitorInput.disabled || seconds > 0 || !visitorInput.value.trim();
  },

  renderMessages(live = false) {
    const stream = $("#visitor-stream");
    const list = this.pending && !this.messages.some((item) => item.client_id === this.pending.client_id)
      ? [...this.messages, { ...this.pending, state: "pending" }]
      : this.messages;
    updateBubbles(stream, list, this.card(), live);
    if (!list.length && this.ready) {
      const empty = document.createElement("p");
      empty.className = "empty";
      const title = document.createElement("strong");
      title.textContent = "你好，初次见面。";
      const hint = document.createElement("span");
      hint.textContent = "和分身说点什么吧";
      empty.append(title, hint);
      stream.append(empty);
    }
    this.scrollToEnd(live);
  },

  scrollToEnd(live) {
    follow($("#visitor-messages"), this, live);
  },
};

function limitVisitorInput() {
  const chars = [...visitorInput.value];
  const limit = visitor.config?.max_message_chars;
  if (chars.length > limit) visitorInput.value = chars.slice(0, limit).join("");
  resizeComposer(visitorInput);
  visitor.updateControls();
}
visitorInput.addEventListener("input", (event) => { if (!event.isComposing) limitVisitorInput(); });
visitorInput.addEventListener("compositionend", limitVisitorInput);
$("#letter-open").addEventListener("click", async () => {
  const nav = navigation, id = visitor.sessionId;
  try {
    const { writeLetter } = await import("./mail.js");
    if (route !== "talk" || nav !== navigation || id !== visitor.sessionId || !visitor.letter || $("#mail").open) return;
    const session = { letter:visitor.letter, limit:Math.min(500, visitor.config.max_message_chars) };
    writeLetter($("#mail"), session, async payload => {
      if (nav !== navigation || visitor.sessionId !== id) throw new Error("会话已改变，请重新连接");
      const result = await requestVisitor("POST", "/letter", { visitor_id:id, ...payload });
      if (visitor.sessionId === id) {
        visitor.letter = result.letter;
        visitor.remaining = result.remaining;
        visitor.updateControls();
      }
      return result;
    });
  } catch {
    toast("暂时无法打开信纸");
  }
});

visitorInput.addEventListener("keydown", (event) => sendOnEnter(event, visitorForm));
visitorForm.addEventListener("submit", (event) => { event.preventDefault(); visitor.submit(); });
$("#visitor-connect").addEventListener("click", () => visitor.enter());

function createMockVisitor(scenario) {
  const config = {
    enabled: scenario !== "disabled", display_name: "小舟 的分身",
    turnstile: { enabled: false, site_key: "" }, max_message_chars: 300, max_messages: 2,
  };
  const messages = [];
  const replies = new Map();
  let remaining = scenario === "exhausted" ? 0 : config.max_messages;
  return async (_method, path, body) => {
    if (path === "/config") return config;
    if (path === "/session") return { visitor_id: "mock-visitor", remaining };
    if (path === "/history") return { messages: [...messages], remaining };
    const { client_id, text } = body;
    if (!replies.has(client_id)) {
      if (!remaining) throw new HttpError(429, { error: { code: "session_limit" } });
      await new Promise((resolve) => setTimeout(resolve, 900));
      const ts = Math.floor(Date.now() / 1000);
      const reply = { id: `mock-${messages.length + 2}`, role: "bot", text: "你好！我是 小舟 的分身。这是一条供离线预览的示例回复。", ts };
      messages.push({ id: `mock-${messages.length + 1}`, role: "user", text, ts, client_id }, reply);
      replies.set(client_id, reply);
      remaining--;
    }
    return { client_id, reply: replies.get(client_id), remaining };
  };
}

/* ---------------- mock backend ---------------- */
function createMockApi(kind = "inner") {
  const loginKey = `mock-login-${kind}`;
  let loggedIn = safeGet(loginKey) === "1";
  const now = Math.floor(Date.now() / 1000);
  let seq = 1;
  const cards = kind === "clone"
    ? [{ id: "clone", name: "分身", subtitle: "日程、提醒和每日摘要" }]
    : [
      { id: "aster", name: "Aster", subtitle: "示例角色 · 冷静、话少" },
      { id: "nova", name: "Nova", subtitle: "示例角色 · 活泼、爱吐槽" },
      { id: "lumen", name: "Lumen", subtitle: "示例角色 · 温柔、慢热" },
    ];
  let active = cards[0].id;
  const store = kind === "clone" ? {
    clone: [
      { role: "bot", text: "早上好。今天的安排：\n· 10:00 周会\n· 15:30 和朋友约了咖啡\n· 晚上记得交房租", ts: now - 5400 },
      { role: "user", text: "明早 9 点提醒我带伞", ts: now - 600 },
      { role: "bot", text: "好，明天 09:00 提醒你带伞。", ts: now - 590 },
    ],
  } : {
    aster: [
      { role: "user", text: "今天好累", ts: now - 86400 - 3600 },
      { role: "bot", text: "又加班了？", ts: now - 86400 - 3580 },
      { role: "bot", text: "先去吃点东西，别空着肚子硬撑。", ts: now - 86400 - 3570 },
      { role: "user", text: "嗯，刚点了外卖", ts: now - 86400 - 3400 },
      { role: "user", text: "早上好", ts: now - 1800 },
      { role: "bot", text: "早。昨晚睡得怎么样？", ts: now - 1790 },
    ],
    nova: [],
    lumen: [{ role: "bot", text: "你来啦。", ts: now - 7200 }],
  };
  for (const [cardId, list] of Object.entries(store)) list.forEach((m) => { m.id = `m${seq++}`; m.card_id = cardId; });
  const replies = [
    ["嗯，我在听。", "然后呢？"],
    ["这个我记得，你上次也提过。"],
    ["哈哈", "你这么一说我也想试试了"],
    ["别急，慢慢来。"],
    ["收到。", "需要我提醒你吗？"],
  ];
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const fail = (status, message) => { throw new HttpError(status, { error: { code: String(status), message } }); };
  const sockets = new Set();
  let changes = [], revision = 0;

  return {
    async request(method, path, data) {
      if (kind === "clone" && path === "/draft") {
        await wait(250);
        const body = data.intent.replace(/[。！？.!?]+$/u, "") || data.intent;
        return { replies: [body + "。", body, body + "！", body + " 🙂"] };
      }
      if (kind === "clone" && path === "/writing-style") {
        if (method === "POST") {
          if (data.revision !== revision) fail(409, "请重新打开");
          changes = data.delta ? [...changes.slice(-2), data.delta] : [];
          revision++;
        }
        const weights = changes[0]?.map((_, i) => changes.reduce((s, row) => s + row[i], 0)) || [];
        return { revision, count: changes.length, weights };
      }
      if (kind === "inner" && path === "/recall") {
        await wait(180);
        const items = ["我平时喜欢安静的窗边。", "朋友喜欢热闹，会带桌游。"].map((text, key) => ({text, key: String(key)}));
        if ("query" in data) return { items };
        return { say: data.use.length ? "找一家能订独立包间的小馆吧，桌面也够大。" : "先问问大家想吃什么，再挑个都好到的地方。" };
      }
      if (kind !== "clone" || path !== "/rehearse") fail(404, "没有这个入口");
      await wait(250);
      return { replies: data.example ? ["公开的话，等我修完再挑一张吧。", "私下看可以，发主页等我弄好再说。"] : ["行，先给你看一眼，别外传啊。"] };
    },
    async me() { await wait(120); if (!loggedIn) fail(401, "未登录"); return { user: { name: "小舟" }, password: true }; },
    async login(password) {
      await wait(400);
      if (!password) fail(401, "密码不对");
      loggedIn = true; safeSet(loginKey, "1");
      return { user: { name: "小舟" }, password: true };
    },
    async logout() { loggedIn = false; safeSet(loginKey, "0"); },
    async importCard(file) {
      await wait(400);
      if (!loggedIn) fail(401, "未登录");
      if (kind !== "inner") fail(409, "当前服务使用临时角色卡或单卡配置");
      if (file.size > 10 * 1024 * 1024) fail(413, "角色卡文件不能超过 10 MB");
      const suffix = file.name.match(/\.(json|png)$/i)?.[1].toLowerCase();
      if (!suffix) fail(400, "角色卡文件需要 .json 或 .png 后缀");
      let name;
      if (suffix === "png") {
        name = file.name.slice(0, -4);
      } else {
        let cardDocument;
        try {
          cardDocument = JSON.parse(await file.text());
        } catch (err) {
          fail(400, err.message);
        }
        if (!["chara_card_v2", "chara_card_v3"].includes(cardDocument?.spec)) fail(400, "需要 Character Card V2 或 V3");
        const rawName = cardDocument.data?.name;
        name = typeof rawName === "string" ? rawName.trim().replace(/\s+/g, " ") : "";
        if (!name) fail(400, "角色卡缺少 data.name");
      }
      let card = cards.find((item) => item.name === name);
      const created = !card;
      if (created) {
        card = { id: `mock-card-${seq++}`, name };
        cards.push(card);
        store[card.id] = [];
      }
      for (const emit of sockets) emit({ type: "cards", cards });
      return { card: { id: card.id, name: card.name }, created, cards: [...cards] };
    },
    socket() {
      const sock = { readyState: 0, onopen: null, onmessage: null, onclose: null };
      const emit = (frame) => sock.readyState === 1 && sock.onmessage?.({ data: JSON.stringify(frame) });
      sock.close = () => { sockets.delete(emit); sock.readyState = 3; sock.onclose?.({ code: 1000 }); };
      sock.send = async (raw) => {
        const f = JSON.parse(raw);
        if (f.type === "history") {
          await wait(150);
          emit({ type: "history", card_id: f.card_id, messages: f.before ? [] : store[f.card_id] || [], has_more: false });
        } else if (f.type === "switch_card") {
          active = f.card_id;
          await wait(120);
          emit({ type: "card_switched", active_card: active });
        } else if (f.type === "send") {
          const cardId = active;
          const ts = Math.floor(Date.now() / 1000);
          const msg = { id: `m${seq++}`, card_id: cardId, role: "user", text: f.text, ts, client_id: f.client_id };
          store[cardId].push(msg);
          await wait(200);
          emit({ type: "ack", client_id: f.client_id, id: msg.id, ts });
          await wait(600);
          for (const text of replies[Math.floor(Math.random() * replies.length)]) {
            emit({ type: "typing", card_id: cardId, on: true });
            await wait(700 + text.length * 60);
            const reply = { id: `m${seq++}`, card_id: cardId, role: "bot", text, ts: Math.floor(Date.now() / 1000) };
            store[cardId].push(reply);
            emit({ type: "message", ...reply });
          }
          emit({ type: "typing", card_id: cardId, on: false });
        } else if (f.type === "ping") {
          emit({ type: "pong" });
        }
      };
      setTimeout(() => {
        if (sock.readyState === 3) return;
        if (!loggedIn) { sock.readyState = 3; sock.onclose?.({ code: 4401 }); return; }
        sock.readyState = 1;
        sockets.add(emit);
        sock.onopen?.();
        emit({ type: "ready", user: { name: "小舟" }, cards, active_card: active, bot_online: true, can_recall: kind === "inner" });
      }, 250);
      return sock;
    },
  };
}

/* ---------------- boot ---------------- */
theme.init();
const landing = initHome();
watchScroll($("#messages"), $("#jump"), chat);
watchScroll($("#visitor-messages"), $("#visitor-jump"), visitor);

// iOS 软键盘可能只压缩 visual viewport，保留双指缩放和正常的文档滚动。
const viewport = window.visualViewport;
if (viewport) {
  function fitKeyboard() {
    if (viewport.scale !== 1) return;
    document.body.style.setProperty("--screen", viewport.height + "px");
    document.body.style.setProperty("--inset", viewport.offsetTop + "px");
  }
  viewport.addEventListener("resize", fitKeyboard);
  viewport.addEventListener("scroll", fitKeyboard);
  fitKeyboard();
}
addEventListener("hashchange", navigate);
navigate();

if ("serviceWorker" in navigator && !MOCK && (location.protocol === "https:" || location.hostname === "localhost")) {
  navigator.serviceWorker.register("sw.js").catch(() => {});
}
