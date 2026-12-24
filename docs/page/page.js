import { WebGLRenderer } from "three";
import { start, part, HIT, BACK, END } from "./scene.js";
const root = document.documentElement, ask = new URLSearchParams(location.search), fixed = ask.has("t") ? +ask.get("t") : null;
async function play() {
  await Promise.all(["450 40px Archivo", "650 40px Archivo"].map((f) => document.fonts.load(f)));
  const view = document.getElementById("view"), road = document.getElementById("road"), renderer = new WebGLRenderer({ canvas: view, antialias: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, innerWidth < 700 ? 2 : 1.75));
  const world = start(renderer), beats = [...document.querySelectorAll(".beat")].map((el) => [el, ...el.dataset.at.split(" ").map(Number)]);
  const order = document.getElementById("order"), said = order.textContent, typed = document.createElement("span"), hidden = document.createElement("span");
  hidden.style.opacity = 0; order.replaceChildren(typed, hidden);
  const gone = (t) => (t >= HIT && t < BACK ? 1 : 0);
  let unit = 1, at = fixed ?? 0, h = fixed === null ? 0 : +(ask.get("h") ?? gone(at)), asked = false, before = 0, past = false;
  const goal = () => fixed ?? Math.min(scrollY / unit, END);
  const tick = (now) => {
    asked = false; const g = goal(), dt = Math.min(50, now - before); before = now;
    at += (g - at) * (1 - Math.exp(-dt / 90)); if (Math.abs(g - at) < 1e-4) at = g;
    const want = gone(at); if (fixed === null) h = want ? Math.min(1, h + dt / 2300) : Math.max(0, h - dt / 700);
    for (const [el, a, b] of beats) el.classList.toggle("on", at >= a && at < b && !(el.dataset.wait && h < 1));
    root.classList.toggle("night", world.night(at) > 0.5);
    const n = Math.round(said.length * part(at, 5.95, 6.7)); if (typed.textContent.length !== n) { typed.textContent = said.slice(0, n); hidden.textContent = said.slice(n); }
    const over = fixed === null && scrollY > road.offsetHeight; if (!over || !past) { world.frame(at, h); root.style.setProperty("--scene", world.colour()); } past = over; // nothing to draw once the story is off the screen
    if (at !== g || (fixed === null && h !== want)) wake();
  };
  const wake = () => { if (!asked) { asked = true; requestAnimationFrame(tick); } };
  const fit = () => { unit = road.offsetHeight / (END + 1); past = false; world.size(view.clientWidth, view.clientHeight); wake(); };
  addEventListener("scroll", () => { if (!asked) before = performance.now(); wake(); }, { passive: true }); addEventListener("resize", fit);
  view.addEventListener("webglcontextlost", () => root.classList.remove("live")); fit();
}
if (root.classList.contains("live")) play().catch((problem) => { console.error(problem); root.classList.remove("live"); });
