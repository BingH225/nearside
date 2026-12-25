import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { dialogSession } from "../web/dialog.js";

const read = (file) => readFileSync(new URL("../web/" + file, import.meta.url), "utf8");
const source = read("app.js").replace(/^import .* from "\.\/(?:home|dialog)\.js";$/gm, "");
const homeSource = read("home.js").replace(/^export /gm, "");
const page = read("index.html");
const prefix = "/clone/api/visitor";
const config = {
  enabled: true, display_name: "示例分身", turnstile: { enabled: false, site_key: "" },
  max_message_chars: 8, max_messages: 2,
};
const session = { visitor_id: "session-1", remaining: 2 };
const ok = (data) => ({ ok: true, status: 200, headers: new Headers(), json: async () => data });
const fail = (status, code, details = {}, headers) => ({
  ok: false, status, headers: new Headers(headers), json: async () => ({ error: { code, ...details } }),
});
const msg = (id, role, text, client_id) => ({ id, role, text, ts: 1700000000, client_id });
const settle = () => new Promise(setImmediate);

function element(tag = "") {
  const listeners = new Map();
  let content = "";
  return {
    tag, children: [], attributes: {}, dataset: {}, style: { setProperty() {} },
    clientWidth: 320, scrollHeight: 48, hidden: false, disabled: false, value: "",
    classList: { add() {}, remove() {}, toggle() {} },
    get textContent() { return content + this.children.map((child) => child.textContent).join(""); },
    set textContent(value) { content = value; this.children = []; },
    get lastElementChild() { return this.children.at(-1); },
    setAttribute(key, value) { this.attributes[key] = value; },
    addEventListener(type, callback) { listeners.set(type, callback); },
    fire(type, data = {}) {
      listeners.get(type)?.({ type, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...data });
    },
    append(...children) {
      for (const child of children) {
        child.remove();
        child.parentElement = this;
        this.children.push(child);
      }
    },
    insertBefore(child, ref) {
      child.remove();
      child.parentElement = this;
      this.children.splice(this.children.indexOf(ref), 0, child);
    },
    click() { if (!this.disabled) this.fire("click"); },
    requestSubmit() { this.fire("submit"); },
    focus() { this.focused = true; },
    remove() {
      const siblings = this.parentElement?.children;
      if (siblings?.includes(this)) siblings.splice(siblings.indexOf(this), 1);
      this.parentElement = null;
    },
  };
}

function setup({ hash = "#/talk", search = "", endpoints = {}, signedIn = [], turnstile = false, socket, storage = new Map() } = {}) {
  const ids = new Map([...page.matchAll(/<([a-z0-9]+)\b[^<>]* id="([^"]+)"([^<>]*)>/g)].map((match) => {
    const [, tag, id, attrs] = match;
    return [id, Object.assign(element(tag), {
      hidden: /\bhidden\b/.test(attrs), disabled: /\bdisabled\b/.test(attrs),
    })];
  }));
  const get = (id) => {
    assert.ok(ids.has(id), "missing element " + id);
    return ids.get(id);
  };
  get("service-status").append(element("span"));
  for (const space of ["talk", "chat"]) {
    get("mode").append(Object.assign(element("button"), { dataset: { space } }));
  }
  const links = ["inner", "clone"].map((targetLink) => Object.assign(element("a"), { dataset: { targetLink } }));
  const scripts = [];
  const widgets = [];
  const removedWidgets = [];
  const body = element("body");
  const calls = [];
  const unexpected = [];
  for (const name of signedIn) storage.set("mock-login-" + name, "1");
  const listeners = new Map();
  const timers = new Map();
  let now = 1700000000000;
  let timerId = 0;
  let serial = 0;
  class TestDate extends Date {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return now; }
  }
  const location = {
    protocol: "https:", hostname: "offline.test", host: "offline.test", search,
    get hash() { return hash; },
    set hash(value) {
      if (hash === value) return;
      hash = value;
      queueMicrotask(() => listeners.get("hashchange")?.());
    },
    replace(value) { this.hash = value; },
  };
  const context = {
    AbortController, dialogSession, URLSearchParams, location, Date: TestDate, navigator: {},
    history: { replaceState(state, title, value) { hash = value; } },
    performance: { now: () => now },
    window: { scrollTo() {} },
    document: {
      body, createElement: element, querySelector: (selector) => get(selector.slice(1)),
      querySelectorAll: () => links,
      head: {
        append(script) {
          scripts.push(script.src);
          if (!turnstile) { unexpected.push(script.src); script.onerror(); return; }
          context.turnstile = {
            ready(callback) { callback(); },
            render(container, options) {
              widgets.push({ container, options });
              return widgets.length;
            },
            remove(id) { removedWidgets.push(id); },
          };
          script.onload();
        },
      },
    },
    crypto: { randomUUID: () => "client-" + ++serial },
    addEventListener: (type, callback) => listeners.set(type, callback),
    requestAnimationFrame: (callback) => callback(),
    setTimeout(callback, delay) {
      const id = ++timerId;
      timers.set(id, { callback, when: now + delay });
      return id;
    },
    clearTimeout: (id) => timers.delete(id),
    matchMedia: () => ({ matches: false }),
    theme: { init() {}, effective: () => "light" },
    loadHomeContent: async (paths) => { calls.push({ home: [...paths] }); },
    scrollToHomeAnchor() {},
    async fetch(url, options) {
      const body = options.body ? JSON.parse(options.body) : undefined;
      const path = url.replace(prefix, "");
      calls.push({ path, method: options.method, body, options });
      const handler = endpoints[path];
      if (!handler) { unexpected.push(url); throw new Error("unexpected fetch"); }
      return handler(body, options);
    },
    WebSocket: socket || function () { unexpected.push("WebSocket"); throw new Error("unexpected WebSocket"); },
  };
  Object.assign(context, runInNewContext(homeSource + `
    makePet = () => ({ pet: { getBoundingClientRect() {} }, land() {} });
    ({ initHome, safeGet, safeSet });
  `, {
    document: context.document, matchMedia: context.matchMedia,
    localStorage: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
  }, { filename: "web/home.js" }));
  runInNewContext(source, context, { filename: "web/app.js" });

  return {
    get, body, calls, location, links, scripts, widgets, removedWidgets, unexpected,
    requests: (path) => calls.filter((call) => call.path === path),
    async navigate(next) { location.hash = next; await settle(); },
    async advance(delta) {
      const end = now + delta;
      while (true) {
        const next = [...timers].sort(([, a], [, b]) => a.when - b.when)[0];
        if (!next || next[1].when > end) break;
        const [id, { when, callback }] = next;
        now = when;
        timers.delete(id);
        callback();
        await settle();
      }
      now = end;
      await settle();
    },
    submit(text) {
      if (text !== undefined) {
        get("visitor-input").value = text;
        get("visitor-input").fire("input");
      }
      get("visitor-composer").requestSubmit();
    },
  };
}

function endpoints(overrides) {
  return {
    "/config": () => ok(config),
    "/session": () => ok(session),
    "/history": () => ok({ messages: [], remaining: 2 }),
    ...overrides,
  };
}

async function storageAfterVisitorEnabled() {
  const storage = new Map();
  setup({ hash: "#/", endpoints: endpoints(), storage });
  await settle();
  return storage;
}

async function assertPrivateOnly(env) {
  assert.equal(env.get("mode").hidden, true);
  assert.equal(env.get("visitor-entry").hidden, true);
  assert.equal(env.get("visitor-retry").hidden, true);
  assert.equal(env.get("private-entry").hidden, false);
  await env.advance(5000);
  assert.equal(env.requests("/config").length, 1);
}

test("home shows only private chat without retrying a 502 on a fresh browser", async () => {
  const env = setup({ hash: "#/", endpoints: { "/config": () => fail(502, "bad_gateway") } });
  await settle();
  await assertPrivateOnly(env);
});

test("home retries unavailable visitor config after five seconds and stops on success or departure", async () => {
  let available = false;
  const env = setup({ hash: "#/", storage: await storageAfterVisitorEnabled(), endpoints: endpoints({
    "/api/me": () => fail(401, "unauthorized"),
    "/config": () => available ? ok(config) : fail(502, "bad_gateway"),
  }) });
  assert.equal(env.get("visitor-retry").hidden, true);
  await settle();
  assert.equal(env.get("mode").hidden, false);
  assert.equal(env.body.dataset.space, "talk");
  assert.equal(env.get("visitor-retry").hidden, false);
  assert.equal(env.get("visitor-entry").hidden, true);
  assert.equal(env.get("private-entry").hidden, true);
  available = true;
  await env.advance(4999);
  assert.equal(env.requests("/config").length, 1);
  await env.advance(1);
  assert.equal(env.get("visitor-retry").hidden, true);
  assert.equal(env.get("visitor-entry").hidden, false);
  await env.advance(5000);
  assert.equal(env.requests("/config").length, 2);

  await env.navigate("#/login");
  available = false;
  await env.navigate("#/");
  assert.equal(env.get("visitor-retry").hidden, false);
  await env.navigate("#/login");
  await env.advance(5000);
  assert.equal(env.requests("/config").length, 3);
});

test("home keeps the chosen side through retries", async () => {
  let response = fail(503, "busy");
  const env = setup({ hash: "#/", storage: await storageAfterVisitorEnabled(), endpoints: { "/config": () => response } });
  await settle();
  const [outside, near] = env.get("mode").children;
  near.onclick();
  assert.equal(env.get("visitor-retry").hidden, true);
  assert.equal(env.get("private-entry").hidden, false);
  await env.advance(5000);
  assert.equal(env.body.dataset.space, "chat");
  response = ok(config);
  await env.advance(5000);
  assert.equal(env.body.dataset.space, "chat");
  assert.equal(env.get("private-entry").hidden, false);
  outside.onclick();
  assert.equal(env.get("visitor-entry").hidden, false);
});

for (const [reason, response] of [["disabled", ok({ enabled: false })], ["404", fail(404, "not_found")]]) {
  test(`home shows only private chat and forgets visitor access after ${reason}`, async () => {
    const storage = await storageAfterVisitorEnabled();
    for (const result of [response, fail(502, "bad_gateway")]) {
      const env = setup({ hash: "#/", storage, endpoints: { "/config": () => result } });
      await settle();
      await assertPrivateOnly(env);
    }
  });
}

test("enabled home entry, session, history, and a slow reply through the visitor route", async () => {
  let finish;
  const env = setup({
    hash: "#/",
    endpoints: endpoints({
      "/history": () => ok({ messages: [msg(1, "bot", "历史回复")], remaining: 1 }),
      "/messages": (body) => new Promise((resolve) => {
        assert.deepEqual(body, { client_id: "client-1", text: "你好😀abcde" });
        finish = () => resolve(ok({ client_id: body.client_id, reply: msg(3, "bot", "新回复"), remaining: 0 }));
      }),
    }),
  });
  await settle();
  assert.equal(env.get("visitor-entry").hidden, false);
  await env.navigate("#/talk");
  assert.equal(env.get("view-talk").hidden, false);
  assert.equal(env.get("view-chat").hidden, true);
  assert.equal(env.get("visitor-name").textContent, "示例分身");
  assert.match(env.get("visitor-stream").textContent, /历史回复/);
  assert.equal(env.get("visitor-remaining").textContent, "剩余 1 条");
  env.submit("你好😀abcdef");
  await env.advance(45000);
  assert.equal(env.get("visitor-typing").hidden, false);
  assert.equal(env.requests("/messages")[0].options.signal.aborted, false);
  finish();
  await settle();
  assert.match(env.get("visitor-stream").textContent, /你好😀abcde.*新回复/);
  assert.equal(env.get("visitor-typing").hidden, true);
  assert.equal(env.get("visitor-remaining").textContent, "剩余 0 条");
  assert.equal(env.get("visitor-input").disabled, true);
  assert.equal(env.get("visitor-send").disabled, true);
  env.submit("继续");
  assert.equal(env.requests("/messages").length, 1);
  assert.deepEqual(env.requests("/session").map((call) => call.body), [{}]);
  assert.ok(env.calls.filter((call) => call.path).every(({ options }) =>
    options.credentials === "same-origin" && options.cache === "no-store"));
  assert.deepEqual(env.unexpected, []);
});

test("disabled visitors get a notice and no session or home link", async () => {
  const env = setup({ endpoints: endpoints({ "/config": () => ok({ ...config, enabled: false }) }) });
  await settle();
  assert.match(env.get("visitor-notice").textContent, /暂未开放/);
  assert.equal(env.get("visitor-composer").hidden, true);
  assert.equal(env.get("visitor-entry").hidden, true);
  assert.equal(env.requests("/session").length, 0);
  assert.deepEqual(env.scripts, []);
});

test("a valid cookie restores history without loading Turnstile", async () => {
  const env = setup({ endpoints: endpoints({
    "/config": () => ok({ ...config, turnstile: { enabled: true, site_key: "fake-site-key" } }),
    "/history": () => ok({ messages: [msg(1, "user", "已存消息")], remaining: 1 }),
  }) });
  await settle();
  assert.deepEqual(env.requests("/session").map((call) => call.body), [{}]);
  assert.match(env.get("visitor-stream").textContent, /已存消息/);
  assert.deepEqual(env.scripts, []);
});

test("Turnstile loads only when needed and takes a fresh token after rejection", async () => {
  const env = setup({
    turnstile: true,
    endpoints: endpoints({
      "/config": () => ok({ ...config, turnstile: { enabled: true, site_key: "fake-site-key" } }),
      "/session": ({ token }) => token === "fake-new-token" ? ok(session) : fail(403, "turnstile_failed"),
    }),
  });
  await settle();
  assert.equal(env.get("visitor-input").disabled, true);
  assert.equal(env.get("visitor-challenge").hidden, false);
  assert.deepEqual(env.scripts, ["https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"]);
  assert.equal(env.widgets[0].options.sitekey, "fake-site-key");
  env.widgets[0].options.callback("fake-old-token");
  await settle();
  assert.match(env.get("visitor-notice").textContent, /验证失败/);
  assert.deepEqual(env.removedWidgets, [1]);
  env.widgets[1].options.callback("fake-new-token");
  await settle();
  assert.deepEqual(env.requests("/session").map((call) => call.body), [
    {}, { token: "fake-old-token" }, { token: "fake-new-token" },
  ]);
  assert.equal(env.get("visitor-input").disabled, false);
  assert.equal(env.get("visitor-challenge").hidden, true);
  assert.equal(env.requests("/history").length, 1);
  assert.equal(env.scripts.length, 1);
});

for (const code of ["no_session", "session_expired"]) {
  test(`401 ${code} restores the session and retries the same message once`, async () => {
    let attempts = 0;
    let sessions = 0;
    const env = setup({ endpoints: endpoints({
      "/session": () => ok({ ...session, visitor_id: "session-" + ++sessions }),
      "/messages": (body) => ++attempts === 1
        ? fail(401, code)
        : ok({ reply: msg(2, "bot", "恢复后回复"), client_id: body.client_id, remaining: 1 }),
    }) });
    await settle();
    env.submit("你好");
    await settle();
    assert.deepEqual(env.calls.filter((call) => call.path).map((call) => call.path),
      ["/config", "/session", "/history", "/messages", "/session", "/history", "/messages"]);
    assert.deepEqual(env.requests("/messages").map((call) => call.body.client_id), ["client-1", "client-1"]);
    assert.match(env.get("visitor-stream").textContent, /你好.*恢复后回复/);
  });
}

test("a second 401 stops automatic retries and offers reconnection", async () => {
  const env = setup({ endpoints: endpoints({ "/messages": () => fail(401, "session_expired") }) });
  await settle();
  env.submit("你好");
  await settle();
  assert.equal(env.requests("/session").length, 2);
  assert.equal(env.requests("/messages").length, 2);
  assert.match(env.get("visitor-notice").textContent, /会话已过期/);
  assert.equal(env.get("visitor-connect").hidden, false);
});

for (const headerOnly of [false, true]) {
  test(`429 rate limit counts down from ${headerOnly ? "Retry-After" : "retry_after"}`, async () => {
    const env = setup({ endpoints: endpoints({
      "/messages": () => headerOnly
        ? fail(429, "rate_limited", {}, { "Retry-After": "3" })
        : fail(429, "rate_limited", { retry_after: 3 }),
    }) });
    await settle();
    env.submit("慢一点");
    await settle();
    assert.match(env.get("visitor-notice").textContent, /3 秒/);
    assert.equal(env.get("visitor-send").disabled, true);
    await env.advance(1000);
    assert.match(env.get("visitor-notice").textContent, /2 秒/);
    env.submit();
    assert.equal(env.requests("/messages").length, 1);
    await env.advance(2000);
    assert.equal(env.get("visitor-send").disabled, false);
    env.submit();
    await settle();
    assert.deepEqual(env.requests("/messages").map((call) => call.body.client_id), ["client-1", "client-1"]);
  });
}

test("network retry uses the original ID and shows each bubble once", async () => {
  let attempts = 0;
  const env = setup({ endpoints: endpoints({
    "/messages": (body) => {
      if (++attempts === 1) throw new TypeError("network down");
      return ok({ reply: msg(2, "bot", "收到"), client_id: body.client_id, remaining: 1 });
    },
  }) });
  await settle();
  env.submit("你好");
  await settle();
  assert.match(env.get("visitor-notice").textContent, /连接失败/);
  assert.equal(env.get("visitor-input").value, "你好");
  env.submit();
  await settle();
  assert.deepEqual(env.requests("/messages").map((call) => call.body.client_id), ["client-1", "client-1"]);
  assert.deepEqual(env.get("visitor-stream").children.filter((node) => node.className?.startsWith("row"))
    .map((row) => row.children.find((child) => child.className === "bubble").textContent), ["你好", "收到"]);
});

test("502 refreshes history and uses the server's remaining quota", async () => {
  let reads = 0;
  const env = setup({ endpoints: endpoints({
    "/history": () => ++reads === 1 ? ok({ messages: [], remaining: 1 })
      : ok({ messages: [msg(1, "user", "已接收的正文", "client-1")], remaining: 0 }),
    "/messages": () => fail(502, "reply_failed"),
  }) });
  await settle();
  env.submit("你好");
  await settle();
  assert.equal(env.requests("/history").length, 2);
  assert.match(env.get("visitor-notice").textContent, /已接收.*未能生成回复/);
  assert.match(env.get("visitor-stream").textContent, /已接收的正文/);
  assert.equal(env.get("visitor-input").disabled, true);
  assert.equal(env.get("visitor-remaining").textContent, "剩余 0 条");
});

for (const [status, code, notice, blocked] of [
  [400, "invalid_message", /长度限制/, false],
  [403, "forbidden_origin", /当前站点/, true],
  [429, "session_limit", /额度已用完/, true],
  [429, "daily_budget_exhausted", /明天再来/, true],
  [503, "busy", /稍后重试/, false],
  [503, "visitors_disabled", /暂未开放/, true],
]) {
  test(`${status} ${code} shows its notice`, async () => {
    const env = setup({ endpoints: endpoints({ "/messages": () => fail(status, code) }) });
    await settle();
    env.submit("你好");
    await settle();
    assert.match(env.get("visitor-notice").textContent, notice);
    assert.equal(env.get("visitor-input").disabled, blocked);
    assert.equal(env.get("visitor-typing").hidden, true);
  });
}

test("IP session limit stops onboarding", async () => {
  const env = setup({ endpoints: endpoints({ "/session": () => fail(429, "ip_session_limit") }) });
  await settle();
  assert.match(env.get("visitor-notice").textContent, /访客会话已用完/);
  assert.equal(env.get("visitor-input").disabled, true);
  assert.equal(env.requests("/history").length, 0);
});

test("mock private chats and card switching keep working alongside visitor chat", async () => {
  const env = setup({ hash: "#/chat", search: "?mock=1", signedIn: ["inner", "clone"] });
  await env.advance(520);
  assert.equal(env.body.dataset.route, "chat");
  assert.equal(env.get("head-name").textContent, "Aster");
  env.get("input").value = "预览输入";
  env.get("input").fire("input");
  env.get("persona-list").children[1].children[0].click();
  await env.advance(270);
  assert.equal(env.get("head-name").textContent, "Nova");
  await env.navigate("#/clone");
  await env.advance(520);
  assert.equal(env.body.dataset.target, "clone");
  assert.equal(env.links[1].attributes["aria-current"], "true");
  assert.equal(env.get("head-name").textContent, "分身");
  await env.navigate("#/talk");
  assert.equal(env.location.hash, "#/talk");
  assert.equal(env.body.dataset.route, "talk");
  assert.equal(env.get("visitor-remaining").textContent, "剩余 2 条");
  env.submit("你好");
  await env.advance(900);
  assert.match(env.get("visitor-stream").textContent, /示例回复/);
  assert.equal(env.get("visitor-remaining").textContent, "剩余 1 条");
  env.submit("第二条");
  await env.advance(900);
  assert.equal(env.get("visitor-input").disabled, true);
  await env.navigate("#/chat");
  await env.advance(400);
  assert.equal(env.get("head-name").textContent, "Nova");
  assert.deepEqual(env.unexpected, []);
  assert.deepEqual(env.scripts, []);
});

for (const enabled of [true, false]) {
  test(`signed-out clone opens ${enabled ? "visitor chat" : "login when visitors are disabled"}`, async () => {
    const env = setup({ hash: "#/clone", endpoints: endpoints({
      "/clone/api/me": () => fail(401, "unauthorized"),
      "/config": () => ok({ ...config, enabled }),
    }) });
    await settle();
    assert.equal(env.location.hash, enabled ? "#/talk" : "#/login/clone");
    assert.equal(env.body.dataset.route, enabled ? "talk" : "login");
    if (!enabled) {
      assert.equal(env.get("login-error").hidden, true);
      assert.equal(env.get("login-field").hidden, false);
      assert.equal(env.get("login-submit").hidden, false);
    }
    assert.deepEqual(env.unexpected, []);
  });
}

test("unreachable clone opens visitor chat with prior access", async () => {
  const env = setup({
    hash: "#/clone", storage: await storageAfterVisitorEnabled(),
    endpoints: {
      "/clone/api/me": () => fail(502, "bad_gateway"),
      "/config": () => fail(502, "bad_gateway"),
    },
  });
  await settle();
  assert.equal(env.location.hash, "#/talk");
  assert.equal(env.body.dataset.route, "talk");
  assert.deepEqual(env.unexpected, []);
});

for (const [failure, hash, request] of [
  ["404", "#/clone", () => fail(404, "not_found")],
  ["502", "#/clone", () => fail(502, "bad_gateway")],
  ["network error", "#/login/clone", () => { throw new TypeError("Failed to fetch"); }],
]) {
  test(`unreachable clone on ${failure} shows setup guidance without a password form`, async () => {
    const env = setup({
      hash,
      endpoints: {
        "/clone/api/me": request,
        "/config": request,
      },
    });
    await settle();
    assert.equal(env.location.hash, "#/login/clone");
    assert.equal(env.body.dataset.route, "login");
    assert.equal(env.get("login-error").hidden, false);
    assert.equal(env.get("login-error").textContent, "连不上分身。还没开启的话，步骤见 docs/clone.md");
    assert.equal(env.get("login-field").hidden, true);
    assert.equal(env.get("login-submit").hidden, true);
    assert.deepEqual(env.unexpected, []);
  });
}

test("signed-in clone login goes straight to private clone chat", async () => {
  const env = setup({ hash: "#/login/clone", search: "?mock=1", signedIn: ["clone"] });
  await env.advance(520);
  assert.equal(env.location.hash, "#/clone");
  assert.equal(env.body.dataset.route, "chat");
  assert.equal(env.body.dataset.target, "clone");
});

const localSession = () => ok({ user: { name: "小舟" }, password: false });

for (const hash of ["#/chat", "#/login", "#/clone", "#/login/clone"]) {
  test(`local ${hash} opens private chat without a login or logout button`, async () => {
    const clone = hash.endsWith("clone");
    const path = clone ? "/clone/api/me" : "/api/me";
    const env = setup({ hash, socket: class {}, endpoints: { [path]: localSession } });
    await settle();
    assert.equal(env.location.hash, clone ? "#/clone" : "#/chat");
    assert.equal(env.body.dataset.route, "chat");
    assert.equal(env.body.dataset.target, clone ? "clone" : "inner");
    assert.equal(env.get("logout").hidden, true);
    assert.ok(!env.get("login-password").focused);
    assert.deepEqual(env.calls.map(call => call.path), [path]);
  });
}

function openTrial(env) {
  const dialog = env.get("trial"), form = env.get("trial-form"), mine = env.get("trial-mine");
  form.elements = [mine, env.get("trial-scene")];
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.fire("close"); };
  env.get("trial-open").click();
  return { dialog, form, mine };
}

test("local Admin restores private clone chat after a 401 without entering visitor chat", async () => {
  const sockets = [];
  const env = setup({
    socket: class { constructor() { sockets.push(this); } close() {} },
    endpoints: endpoints({
      "/clone/api/me": localSession,
      "/clone/api/rehearse": () => fail(401, "unauthorized"),
    }),
  });
  await settle();
  await env.navigate("#/login/clone");
  assert.equal(env.location.hash, "#/clone");
  const { dialog, form, mine } = openTrial(env);
  mine.value = "稍后回复";
  form.requestSubmit();
  await settle();
  assert.equal(dialog.open, false);
  assert.equal(env.requests("/clone/api/me").length, 2);
  assert.equal(sockets.length, 2);
  assert.equal(env.body.dataset.route, "chat");
  assert.equal(env.location.hash, "#/clone");
  assert.deepEqual(env.unexpected, []);
});

for (const password of [true, false]) {
  test("4401 " + (password ? "returns to a focused login" : "renews the local session and reconnects"), async () => {
    const sockets = [];
    const env = setup({
      hash: "#/chat", socket: class { constructor() { sockets.push(this); } },
      endpoints: { "/api/me": () => ok({ user: { name: "小舟" }, password }) },
    });
    await settle();
    assert.equal(env.get("logout").hidden, !password);
    sockets[0].onclose({ code: 4401 });
    await settle();
    assert.equal(env.location.hash, password ? "#/login" : "#/chat");
    assert.equal(env.body.dataset.route, password ? "login" : "chat");
    assert.equal(!!env.get("login-password").focused, password);
    assert.equal(env.requests("/api/me").length, password ? 1 : 2);
    assert.equal(sockets.length, password ? 1 : 2);
  });
}

test("password_required shows the server message, with visitor access before Admin", async () => {
  const message = "还没有设置网页密码，只能在本机打开";
  const blocked = () => fail(401, "password_required", { message });
  const env = setup({ hash: "#/clone", endpoints: endpoints({
    "/clone/api/me": blocked,
    "/api/me": () => fail(401, "unauthorized"),
    "/api/login": blocked,
  }) });
  await settle();
  assert.equal(env.location.hash, "#/talk");
  await env.navigate("#/login/clone");
  function checkNotice() {
    assert.equal(env.body.dataset.route, "login");
    assert.equal(env.get("login-error").hidden, false);
    assert.equal(env.get("login-error").textContent, message);
    assert.equal(env.get("login-field").hidden, true);
    assert.equal(env.get("login-submit").hidden, true);
  }
  checkNotice();
  await env.navigate("#/chat");
  assert.equal(env.location.hash, "#/login");
  assert.equal(env.get("login-field").hidden, false);
  assert.equal(env.get("login-submit").hidden, false);
  assert.equal(env.get("login-password").focused, true);
  env.get("login-password").value = "synthetic";
  env.get("login-form").requestSubmit();
  await settle();
  checkNotice();
  await env.navigate("#/login/clone");
  assert.equal(env.get("login-password").value, "");
  assert.deepEqual(env.unexpected, []);
});

test("private trial compares on a changed condition without exposing the current answer", async () => {
  const env = setup({
    hash: "#/clone", socket: class { close() {} },
    endpoints: {
      "/clone/api/me": () => ok({ user: { name: "小舟" }, password: true }),
      "/clone/api/rehearse": (body) => ok({ replies: body.example ? ["独立候选", "示范候选"] : ["初答"] }),
    },
  });
  await settle();
  assert.equal(env.get("trial-open").hidden, false);
  const { dialog, form, mine } = openTrial(env);
  const scene = env.get("trial-scene").value;
  mine.value = "第一题本人的回答";
  form.requestSubmit();
  form.requestSubmit();
  await settle();
  const trials = () => env.requests("/clone/api/rehearse");
  assert.equal(trials().length, 1);
  assert.deepEqual(trials()[0].body, { scene });
  assert.equal(env.get("trial-answer").textContent, mine.value);
  env.get("trial-next").click();
  const next = env.get("trial-scene").value;
  assert.notEqual(scene, next);
  mine.value = "第二题答案不能泄露";
  form.requestSubmit();
  await settle();
  assert.deepEqual(trials()[1].body, { scene: next, example: { scene, reply: "第一题本人的回答" } });
  const options = env.get("trial-options");
  assert.doesNotMatch(options.textContent, /参考了上题|独立作答/);
  options.children.find((item) => item.textContent.includes("示范候选")).onclick();
  assert.match(options.textContent, /参考了上题 · 你的选择/);
  assert.equal(env.get("msg-stream").textContent, "");
  await env.navigate("#/");
  assert.equal(dialog.open, false);
  assert.equal(mine.value + options.textContent + env.get("trial-answer").textContent, "");
});

test("the private composer sends only submitted messages during a burst", async () => {
  let socket;
  class Socket {
    constructor() { socket = this; this.readyState = 0; this.sent = []; }
    send(raw) { this.sent.push(JSON.parse(raw)); }
  }
  const env = setup({
    hash: "#/chat", socket: Socket, endpoints: {
      "/api/me": () => ok({ user: { name: "小舟" }, password: true }),
    },
  });
  await settle();
  socket.readyState = 1;
  socket.onopen();
  socket.onmessage({ data: JSON.stringify({
    type: "ready", active_card: "aster", cards: [{ id: "aster", name: "Aster" }],
  }) });

  const input = env.get("input");
  for (const message of ["现在几点了", "你清楚吗"]) {
    input.fire("compositionstart");
    input.fire("compositionupdate", { data: "zh" });
    input.value = message;
    input.fire("input");
    await env.advance(900);
    env.get("composer").requestSubmit();
  }
  assert.deepEqual(socket.sent, [
    { type: "history", card_id: "aster" },
    { type: "send", client_id: "client-1", text: "现在几点了" },
    { type: "send", client_id: "client-2", text: "你清楚吗" },
  ]);
  assert.deepEqual(env.unexpected, []);
});

test("the mock can open directly with no quota", async () => {
  const env = setup({ search: "?mock=1&mock_visitor=exhausted" });
  await settle();
  assert.equal(env.get("visitor-input").disabled, true);
  assert.match(env.get("visitor-notice").textContent, /额度已用完/);
  assert.deepEqual(env.unexpected, []);
});

test("a pending owner auth check cannot redirect away from the visitor view", async () => {
  let resolveOwner;
  const env = setup({ hash: "#/clone", endpoints: endpoints({
    "/clone/api/me": () => new Promise((resolve) => { resolveOwner = resolve; }),
  }) });
  await env.navigate("#/talk");
  resolveOwner(fail(401, "unauthorized"));
  await settle();
  assert.equal(env.location.hash, "#/talk");
  assert.equal(env.get("view-talk").hidden, false);
  assert.equal(env.get("visitor-input").disabled, false);
  assert.deepEqual(env.unexpected, []);
});

test("the project landing never fetches the personal bio", async () => {
  const env = setup({ hash: "#/", endpoints: endpoints() });
  await settle();
  assert.deepEqual(env.calls.map((call) => call.path), ["/config"]);
  assert.ok(!page.includes("data-slot=\"about-body\""));
  assert.match(page, />Outside<\/button>/);
  assert.match(page, />Nearside<\/button>/);
});

test("drafts stay with their private target and card, and logout clears them", async () => {
  const env = setup({ hash: "#/chat", search: "?mock=1", signedIn: ["inner", "clone"] });
  await env.advance(600);
  const field = env.get("input");
  field.value = "未发送的示例";
  field.fire("input");
  env.get("persona-list").children[1].children[0].click();
  assert.equal(env.get("send").disabled, true);
  await env.advance(300);
  assert.equal(field.value, "");
  await env.navigate("#/clone");
  await env.advance(140); // /me 已通过，分身历史还未返回
  assert.equal(env.get("msg-stream").textContent, "");
  await env.advance(600);
  assert.equal(field.value, "");
  await env.navigate("#/talk");
  assert.equal(env.get("visitor-input").value, "");
  await env.navigate("#/chat");
  await env.advance(600);
  env.get("persona-list").children[0].children[0].click();
  await env.advance(300);
  assert.equal(field.value, "未发送的示例");
  env.get("logout").click();
  await settle();
  assert.equal(env.location.hash, "#/");
  assert.equal(field.value, "");
  assert.equal(env.get("msg-stream").textContent, "");
});

test("composition, Safari 229 and Shift+Enter do not send in either composer", async () => {
  const env = setup({ hash: "#/chat", search: "?mock=1", signedIn: ["inner"] });
  await env.advance(600);
  for (const id of ["input", "visitor-input"]) {
    if (id === "visitor-input") await env.navigate("#/talk");
    const field = env.get(id);
    field.value = "合成文本";
    field.fire("input");
    for (const state of [{ isComposing: true }, { keyCode: 229 }, { shiftKey: true }]) {
      field.fire("keydown", { key: "Enter", ...state });
      assert.equal(field.value, "合成文本");
    }
    field.fire("keydown", { key: "Enter" });
    assert.equal(field.value, "");
  }
});

test("only the inner mock accepts a synthetic card", async () => {
  const env = setup({ hash: "#/chat", search: "?mock=1", signedIn: ["inner", "clone"] });
  await env.advance(600);
  const picker = env.get("card-file");
  picker.files = [{ name: "sample.json", size: 80, text: async () => JSON.stringify({ spec: "chara_card_v2", data: { name: "Lyra" } }) }];
  picker.fire("change");
  await env.advance(500);
  assert.match(env.get("persona-list").textContent, /Lyra/);
  assert.match(env.get("toast").textContent, /已导入/);
  await env.navigate("#/clone");
  await env.advance(600);
  picker.fire("change");
  await env.advance(500);
  assert.doesNotMatch(env.get("persona-list").textContent, /Lyra/);
});

test("a late visitor poll cannot restart after going home", async () => {
  let finish;
  const env = setup({ endpoints: endpoints({
    "/config": () => ok({ ...config, async_replies: true }),
    "/history": () => new Promise((resolve) => { finish = resolve; }),
  }) });
  await settle();
  finish(ok({ messages: [], pending: true, remaining: 2 }));
  await settle();
  await env.advance(900);
  await env.navigate("#/");
  finish(ok({ messages: [msg(1, "bot", "迟到的示例")], pending: true, typing: true, remaining: 1 }));
  await settle();
  await env.advance(4000);
  assert.equal(env.requests("/history").length, 2);
  assert.equal(env.get("visitor-typing").hidden, true);
  assert.doesNotMatch(env.get("visitor-stream").textContent, /迟到的示例/);
});

test("rejected interruption keeps the draft and follows the previous reply", async () => {
  let completed = false;
  const env = setup({ endpoints: endpoints({
    "/config": () => ok({ ...config, async_replies: true }),
    "/messages": () => fail(429, "rate_limited", { retry_after: 2 }),
    "/history": () => ok({ messages: completed ? [msg(1, "bot", "上一轮回复")] : [], pending: !completed, remaining: 1 }),
  }) });
  await settle();
  env.submit("插话");
  await settle();
  completed = true;
  await env.advance(1000);
  assert.match(env.get("visitor-stream").textContent, /上一轮回复/);
  assert.equal(env.get("visitor-input").value, "插话");
  assert.equal(env.get("visitor-send").disabled, true);
});

test("the offline shell does not intercept visitor API requests", () => {
  const handlers = {};
  runInNewContext(read("sw.js"), {
    URL, location: { origin: "https://offline.test" },
    self: { addEventListener: (type, handler) => { handlers[type] = handler; } },
  });
  for (const path of ["/config", "/history"]) {
    handlers.fetch({
      request: { url: "https://offline.test" + prefix + path, method: "GET" },
      respondWith() { assert.fail("service worker intercepted " + path); },
    });
  }
});

test("async visitor can interrupt the typing indicator and receive multiple bubbles", async () => {
  const messages = [];
  let done = false;
  const env = setup({ endpoints: endpoints({
    "/config": () => ok({ ...config, async_replies: true }),
    "/history": () => ok({ messages: [...messages], pending: !!messages.length && !done,
      typing: !!messages.length && !done, remaining: 2 - Math.min(2, messages.length) }),
    "/messages": ({ text, client_id }) => {
      messages.push({ ...msg(messages.length + 1, "user", text), client_id });
      return ok({ pending: true, typing: false, client_id, remaining: 2 - messages.length });
    },
  }) });
  await settle();
  env.submit("周六");
  await settle();
  await env.advance(1000);
  assert.equal(env.get("visitor-typing").hidden, false);
  assert.equal(env.get("visitor-input").disabled, false);
  env.submit("改周日");
  await settle();
  assert.equal(env.get("visitor-typing").hidden, true);
  messages.push(msg(3, "bot", "行啊"), msg(4, "bot", "那就周日"));
  done = true;
  await env.advance(900);
  assert.match(env.get("visitor-stream").textContent, /周六.*改周日.*行啊.*那就周日/);
  const count = env.requests("/history").length;
  await env.advance(10000);
  assert.equal(env.requests("/history").length, count);
});
