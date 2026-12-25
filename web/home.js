const $ = (selector) => document.querySelector(selector);
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
export function safeGet(key) { try { return localStorage.getItem(key); } catch { return null; } }
export function safeSet(key, value) {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch { /* 隐私模式 */ }
}

export const theme = {
  init() {
    const apply = (dark) => {
      document.documentElement.dataset.theme = dark ? "dark" : "light";
      $('meta[name="theme-color"]').content = dark ? "#181627" : "#dfdcff";
    };
    apply(safeGet("theme") === "dark");
    $("#theme-toggle").addEventListener("click", () => {
      apply(this.effective() !== "dark");
      safeSet("theme", this.effective());
    });
  },
  effective() { return document.documentElement.dataset.theme; },
};

const clamp = (x) => Math.max(-1, Math.min(x, 1));

// 在椭球上由外向内梳毛。相邻毛束共享方向，单根纤维有自己的长度、卷曲和反光。
function makeFur(warm) {
  const undercoat = document.createElement("canvas");
  undercoat.width = undercoat.height = 640;
  const ctx = undercoat.getContext("2d");
  const colors = Array.from({ length: 40 }, (_, i) => {
    const v = i / 39;
    return warm ? `hsl(${18 + 21*v} 90% ${60 + v*40}%)`
      : `hsl(${247 + 17*v} ${72 + 16*v}% ${33 + 58*v}%)`;
  });
  const light = ctx.createRadialGradient(225, 136, 40, 300, 278, 336);
  light.addColorStop(0, colors[35]);
  light.addColorStop(.6, colors[21]);
  light.addColorStop(1, colors[6]);
  ctx.fillStyle = light;
  ctx.beginPath();
  ctx.ellipse(320, 314, 261, 246, 0, 0, Math.PI * 2);
  ctx.fill();

  const fibers = colors.map(() => []);
  const random = Math.random;
  for (let i = 42000; i > 0; i--) {
    const radius = Math.sqrt(i / 42000);
    const angle = random() * Math.PI * 2;
    const u = Math.cos(angle) * radius, v = Math.sin(angle) * radius;
    const z = Math.sqrt(1 - radius * radius);
    const x = 320 + 264*u*(1 + .055*v);
    const y = 307 + 244*v + 11*v*v;
    const flow = Math.sin(9*u + 4*v) + .6*Math.sin(24*v - 13*u) + .3*Math.cos(51*u + 9*v);
    const length = 15 + random()*23 + 3*flow;
    const dx = (u + .28*flow + .62*(random() - .5))*length;
    const dy = (v + .45*z + .18*Math.cos(16*u) + .5*(random() - .5))*length;
    const curl = (random() - .5)*21 + flow*6;
    const brightness = .29 + .42*z - .16*u - .32*v + .034*flow + .21*radius**10;
    const tone = Math.round(39 * Math.max(0, Math.min(1, brightness + (random() - .46)*.23)));
    if (i % 6 === 0) {
      fibers[tone].push({ x, y, dx, dy, curl });
    } else {
      ctx.lineWidth = random()*1.35 + .55;
      ctx.strokeStyle = colors[tone];
      ctx.globalAlpha = .33 + random()*.45;
      ctx.beginPath();
      ctx.moveTo(x, y);
      ctx.quadraticCurveTo(x + dx*.6 + curl, y + dy*.35, x + dx, y + dy);
      ctx.stroke();
    }
  }
  return { undercoat, colors, fibers };
}

function makePet(home, warm) {
  const pet = $("#plush").content.firstElementChild.cloneNode(true);
  pet.classList.add(warm ? "apricot" : "violet");
  home.append(pet);
  const ctx = pet.querySelector("canvas").getContext("2d");
  const face = pet.querySelector(".face");
  const { undercoat, colors, fibers } = makeFur(warm);
  let frame, last = 0, point, wave, bounce;

  // 底绒只绘制一次。分色批量画表层长毛，波峰从落点向外扩散，衰减后停止请求帧。
  function paint(now) {
    frame = null;
    const age = wave ? Math.max(0, now - wave.start) / 940 : 1;
    const moving = age < 1 && !reduced.matches && document.body.dataset.route === "home";
    if (moving) {
      frame = requestAnimationFrame(paint);
      if (now - last < 20) return;
    }
    last = now;
    ctx.clearRect(0, 0, 640, 640);
    ctx.globalAlpha = 1;
    ctx.drawImage(undercoat, 0, 0);
    if (moving && !wave.breeze) {
      // 毛束被拨开时，露出颜色较深的绒根。
      const shade = ctx.createRadialGradient(wave.x, wave.y, 0, wave.x, wave.y, 115);
      shade.addColorStop(0, warm ? "#9c451725" : "#27095634");
      shade.addColorStop(1, "transparent");
      ctx.globalCompositeOperation = "source-atop";
      ctx.fillStyle = shade;
      ctx.globalAlpha = (1 - age)**2;
      ctx.fillRect(0, 0, 640, 640);
      ctx.globalCompositeOperation = "source-over";
    }
    ctx.globalAlpha = .68;
    ctx.lineWidth = 1;
    for (const [i, group] of fibers.entries()) {
      ctx.strokeStyle = colors[i];
      ctx.beginPath();
      for (const { x, y, dx, dy, curl } of group) {
        let bx = 0, by = 0;
        if (moving && wave.breeze) {
          bx = Math.sin(age*7 - y/89)*Math.sin(Math.PI*age)*11;
          by = Math.cos(age*6 + x/86)*Math.sin(Math.PI*age)*6;
        } else if (moving) {
          const rx = x - wave.x, ry = y - wave.y;
          const d = Math.sqrt(rx*rx + ry*ry) + 1;
          const t = Math.max(0, age - d/960);
          const lift = Math.max(0, 1 - d/234) * (1 - age)**2;
          const push = lift * (Math.cos(t*13)*43 + 17);
          bx = rx/d * push + wave.dx * lift;
          by = ry/d * push + wave.dy * lift;
        }
        ctx.moveTo(x, y);
        ctx.quadraticCurveTo(x + dx*.5 + curl + bx*.22, y + dy*.36 + by*.22, x + dx*1.25 + bx, y + dy*1.25 + by);
      }
      ctx.stroke();
    }
  }
  paint(0);
  // 只在可见的主页偶尔吹过一阵风，聊天时停下。
  setInterval(() => {
    if (reduced.matches || document.hidden || frame || point || document.body.dataset.route !== "home") return;
    wave = { start: performance.now(), breeze: true };
    frame = requestAnimationFrame(paint);
  }, warm ? 7200 : 6500);

  function brush(event) {
    if (reduced.matches || flight) return;
    const r = pet.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const x = (event.clientX - r.left)*640/r.width, y = (event.clientY - r.top)*640/r.height;
    const dx = point ? clamp((x - point.x)/28)*52 : 0;
    const dy = point ? clamp((y - point.y)/28)*52 : 0;
    point = { x, y };
    wave = { x, y, dx, dy, start: performance.now() };
    if (!frame) frame = requestAnimationFrame(paint);
  }
  home.addEventListener("pointermove", brush);
  home.addEventListener("pointerup", () => { point = null; });
  home.addEventListener("pointerleave", () => { point = null; });
  home.addEventListener("pointerdown", (e) => {
    brush(e);
    if (reduced.matches) return;
    bounce?.cancel();
    bounce = pet.querySelector(".coat").animate([
      { scale: "1" }, { scale: "1.09 .87", offset: .23 },
      { scale: ".96 1.07", offset: .53 }, { scale: "1" },
    ], { duration: 515, easing: "ease-out" });
  });
  function look(x, y) {
    face.style.translate = `${x*22}% ${y*29}%`;
  }

  // 让同一个角色穿过页面边界。中途反向时以屏幕上的实际位置作为下一段起点。
  let flight;
  function land(destination, from) {
    if (flight) {
      flight.onfinish = null;
      flight.cancel();
    }
    flight = null;
    pet.removeAttribute("style");
    destination.append(pet);
    look(0, 0);
    const to = destination.getBoundingClientRect();
    if (!from?.width || !to.width || reduced.matches || (from.width === to.width && from.left === to.left && from.top === to.top)) return;
    document.body.append(pet);
    Object.assign(pet.style, {
      position: "fixed", zIndex: "20", pointerEvents: "none",
      width: to.width + "px", height: to.height + "px", left: to.left + "px", top: to.top + "px",
    });
    const x = from.left - to.left + (from.width - to.width)/2;
    const y = from.top - to.top + (from.height - to.height)/2;
    const scale = from.width/to.width;
    const transform = (k, size, tilt) => `translate(${x*k}px,${y*k}px) scale(${size}) rotate(${tilt}deg)`;
    flight = pet.animate([
      { transform: transform(1, scale, 0) },
      { transform: transform(.45, .55 + .45*scale, -13), offset: .48 },
      { transform: "none" },
    ], { duration: 540, easing: "cubic-bezier(.32,0,.15,1)" });
    flight.onfinish = () => {
      pet.removeAttribute("style");
      destination.append(pet);
      flight = null;
    };
  }
  return { pet, home, look, land };
}

export function initHome() {
  const plum = makePet($("#plum"), false), peach = makePet($("#peach"), true);
  const mode = $("#mode");
  let space = "talk";
  let enabled; // 首次加载时未赋值，临时连接失败时为 null。

  function select(next = space) {
    space = next;
    const current = enabled === false ? "chat" : space;
    document.body.dataset.space = current;
    for (const button of mode.children) button.setAttribute("aria-pressed", String(button.dataset.space === current));
    $("#visitor-entry").hidden = !enabled || current !== "talk";
    $("#visitor-retry").hidden = enabled !== null || current !== "talk";
    $("#private-entry").hidden = current !== "chat";
    $("#tagline").textContent = current === "chat" ? "和自己的 AI 伙伴说说话。" : "一个陪你聊天，一个替你相见。";
  }
  for (const button of mode.children) {
    button.onclick = () => select(button.dataset.space);
    button.onkeydown = (event) => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === "ArrowLeft" ? mode.firstElementChild : mode.lastElementChild;
      next.focus();
      select(next.dataset.space);
    };
  }

  // 玻璃镜片可直接拖动，轻点、方向键共用同一组按钮。
  let drag;
  mode.addEventListener("pointerdown", (e) => {
    if (!e.isPrimary || e.button !== 0) return;
    drag = { start: e.clientX, box: mode.getBoundingClientRect(), moved: false };
  });
  mode.addEventListener("pointermove", (e) => {
    if (!drag || !e.isPrimary) return;
    const { start, box } = drag;
    if (!drag.moved && Math.abs(e.clientX - start) < 6) return;
    drag.moved = true;
    mode.setPointerCapture(e.pointerId);
    const position = Math.max(0, Math.min(1, (e.clientX - box.left)/box.width*2 - .5));
    mode.classList.add("dragging");
    mode.style.setProperty("--shift", position*100 + "%");
  });
  function release(e) {
    if (!drag || !e.isPrimary) return;
    if (e.type === "pointerup" && drag.moved) {
      select(e.clientX < drag.box.left + drag.box.width/2 ? "talk" : "chat");
    }
    mode.classList.remove("dragging");
    mode.style.removeProperty("--shift");
    drag = null;
  }
  mode.addEventListener("pointercancel", release);
  mode.addEventListener("pointerup", release);
  mode.addEventListener("pointerleave", release);

  $("#view-home").addEventListener("pointermove", (e) => {
    if (reduced.matches) return;
    for (const { home, look } of [plum, peach]) {
      const r = home.getBoundingClientRect();
      look(clamp((e.clientX - r.left)/r.width - .5), clamp((e.clientY - r.top)/r.height - .5));
    }
  });
  $("#view-home").addEventListener("pointerleave", () => { plum.look(0, 0); peach.look(0, 0); });

  return {
    access(available) {
      enabled = available;
      mode.hidden = available === false;
      select();
    },
    capture() {
      const before = [plum, peach].map(({ pet }) => pet.getBoundingClientRect());
      return (next) => {
        plum.land(next === "chat" ? $("#private-pet") : next === "login" ? $("#login-pet") : plum.home, before[0]);
        peach.land(next === "talk" ? $("#visitor-pet") : peach.home, before[1]);
      };
    },
  };
}
