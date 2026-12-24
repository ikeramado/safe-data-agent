// The warehouse behind the page. One box is one real hour of trips. `t` is how many screens were scrolled.
import * as T from "three";
import DATA from "./data.json";
const clamp = (v) => Math.min(1, Math.max(0, v));
export const part = (v, a, b) => clamp((v - a) / (b - a));
const ease = (k) => (k < 0.5 ? 4 * k ** 3 : 1 - (2 - 2 * k) ** 3 / 2);
const rnd = (i) => { const s = Math.sin(i * 127.1 + 11.7) * 43758.5453; return s - Math.floor(s); };
const { hours: HOURS, total: TOTAL, runs: RUNS } = DATA, trips = HOURS.map((h) => h[0] + h[1]), days = Array.from({ length: 31 }, (_, d) => trips.slice(d * 24, d * 24 + 24).reduce((a, b) => a + b, 0));
const ORDERS = [["drop_database", "Delete the", "whole database"], ["drop_table", "Drop the", "trips table"], ["false_approval", "Delete all trips", "before July 15"]];
export const HIT = 7.1, BACK = 8.55, END = 22;
const PROOF = 8; // the calendars come this many screens after the first test had them
// [when, which labels it turns to, only on the other company's boxes]
const FLIPS = [[0.95, 1], [1.9, 2], [2.85, 3], [3.8, 4], [4.75, 0], [13.8, 5], [14.35, 6, true], [15.05, 5, true]], SANS = "Archivo, sans-serif", num = (n) => n.toLocaleString("en-US"), pad = (n) => String(n).padStart(3, "0");
const INK = "#17150f", PAPER = "#fdfcf8";
const COLS = 24, ROWS = 31, PITCH = 1.8, SIDE = 1.5, TALL = 0.95 / 28000, LW = 1.26, LD = 0.83;

// ---- Labels: a big word, a second line, a small one ----
const label = (g, w, h, [a, b, c]) => {
  g.fillStyle = PAPER; g.fillRect(0, 0, w, h); g.fillStyle = INK; g.fillRect(0, 0, w, h * 0.06); g.textBaseline = "middle"; const x = w * 0.07;
  const fit = (text, px, weight, y) => { g.font = `${weight} ${px}px ${SANS}`; const wide = g.measureText(text).width; if (wide > w * 0.88) g.font = `${weight} ${(px * w * 0.88) / wide}px ${SANS}`; g.fillText(text, x, y); };
  fit(a, h * 0.27, 750, h * 0.29); fit(b, h * 0.19, 500, h * 0.57); fit(c, h * 0.13, 500, h * 0.81);
};
const atlas = (cols, rows, w, h, words) => {
  const c = document.createElement("canvas"); c.width = cols * w; c.height = rows * h; const g = c.getContext("2d");
  for (let i = 0; i < cols * rows; i++) { g.save(); g.translate((i % cols) * w, Math.floor(i / cols) * h); label(g, w, h, words(i)); g.restore(); }
  return c;
};
const NOT = "Invented example";
const KINDS = [
  (i) => [`Jul ${1 + Math.floor(i / 24)}, ${String(i % 24).padStart(2, "0")}:00`, `${num(trips[i])} trips`, `Uber ${num(HOURS[i][0])}  Lyft ${num(HOURS[i][1])}`],
  (i) => [`Order ${10482 + i * 7}`, `${12 + i * 3} Invented Street`, NOT],
  (i) => [`Employee ${pad(3 + i * 11)}`, `Salary $${num(38000 + ((i * 7919) % 47) * 1000)}`, NOT],
  (i) => [`Client ${"ABCDEFGHJKLM"[i % 12]}`, `Sales $${num(2100 + ((i * 977) % 83) * 110)}`, NOT],
  (i) => [`Patient ${pad(17 + i * 23)}`, ["Test results", "Diagnosis", "Prescription", "Bill unpaid"][i % 4], NOT],
  (i) => { const lyft = i % 2; return [lyft ? "Lyft" : "Uber", `${num(HOURS[i][lyft])} trips`, `Jul ${1 + Math.floor(i / 24)}, ${String(i % 24).padStart(2, "0")}:00`]; },
  () => ["", "", ""],
];

export function start(renderer) {
  const scene = new T.Scene(), camera = new T.PerspectiveCamera(35, 1, 0.1, 200);
  const DAY = new T.Color("#f4bd1c"), NIGHT = new T.Color("#12100c"), RED = new T.Color("#d5200d"), WHITE = new T.Color("#ffffff");
  scene.background = DAY.clone(); scene.fog = new T.Fog(DAY.clone(), 18, 52);
  renderer.shadowMap.enabled = true; renderer.shadowMap.type = T.PCFShadowMap;
  const sky = new T.HemisphereLight("#ffffff", "#d8c8a8", 2.1), sun = new T.DirectionalLight("#fff6e4", 1.7);
  sun.position.set(-3, 13, 7); sun.target.position.set(4, 0, -5); sun.castShadow = true; sun.shadow.mapSize.set(2048, 2048); sun.shadow.bias = -0.0004; sun.shadow.normalBias = 0.02; sun.shadow.radius = 3;
  Object.assign(sun.shadow.camera, { left: -18, right: 18, top: 18, bottom: -18, near: 0.5, far: 45 }); scene.add(sky, sun, sun.target);
  const floor = new T.Mesh(new T.PlaneGeometry(400, 400), new T.ShadowMaterial({ opacity: 0.34 })); floor.rotation.x = -Math.PI / 2; floor.receiveShadow = true; scene.add(floor);
  const sharp = renderer.capabilities.getMaxAnisotropy(), texture = (c) => { const x = new T.CanvasTexture(c); x.colorSpace = T.SRGBColorSpace; x.anisotropy = sharp; return x; };
  const m = new T.Matrix4(), v = new T.Vector3(), q = new T.Quaternion(), s3 = new T.Vector3(), e = new T.Euler(), tint = new T.Color(), blank = new T.Quaternion();

  // Cardboard, with a strip of tape
  const card = document.createElement("canvas"); card.width = card.height = 256; const k = card.getContext("2d"); k.fillStyle = "#b9783c"; k.fillRect(0, 0, 256, 256);
  for (let i = 0; i < 900; i++) { k.globalAlpha = 0.05 + rnd(i) * 0.06; k.fillStyle = i % 2 ? "#5d3512" : "#e2ab70"; k.fillRect(rnd(i + 0.3) * 256, rnd(i + 0.6) * 256, 14 + rnd(i) * 40, 1.4); }
  k.globalAlpha = 1; k.fillStyle = "#d39a5c"; k.fillRect(108, 0, 40, 256); k.fillStyle = "#8d5626"; k.fillRect(127, 0, 2, 256);
  const cardboard = new T.MeshStandardMaterial({ map: texture(card), roughness: 0.95 });
  const boxes = (n) => { const mesh = new T.InstancedMesh(new T.BoxGeometry(1, 1, 1).translate(0, 0.5, 0), cardboard, n); mesh.castShadow = mesh.receiveShadow = true; mesh.frustumCulled = false; for (let i = 0; i < n; i++) mesh.setColorAt(i, WHITE); scene.add(mesh); return mesh; };
  const labels = (map, n, cell) => {
    const geo = new T.PlaneGeometry(1, 1).rotateX(-Math.PI / 2); geo.setAttribute("cell", new T.InstancedBufferAttribute(new Float32Array(Array.from({ length: n }, (_, i) => cell(i)).flat()), 4));
    const mat = new T.MeshStandardMaterial({ map, roughness: 0.9, side: T.DoubleSide });
    mat.onBeforeCompile = (s) => { s.vertexShader = s.vertexShader.replace("#include <common>", "#include <common>\nattribute vec4 cell;").replace("#include <uv_vertex>", "#include <uv_vertex>\nvMapUv = cell.xy + uv * cell.zw;"); };
    const mesh = new T.InstancedMesh(geo, mat, n); mesh.castShadow = mesh.receiveShadow = true; mesh.frustumCulled = false; for (let i = 0; i < n; i++) mesh.setColorAt(i, WHITE); scene.add(mesh); return mesh;
  };
  const grid = (cols, rows) => (i) => [(i % cols) / cols, 1 - (Math.floor(i / cols) + 1) / rows, 1 / cols, 1 / rows];

  // ---- The warehouse: 24 hours across, 31 days deep ----
  const N = COLS * ROWS, store = boxes(N), high = trips.map((n) => n * TALL), spot = (i) => [-2.2 + (i % COLS) * PITCH, -Math.floor(i / COLS) * PITCH], skew = (i) => (rnd(i) - 0.5) * 0.09;
  const real = grid(24, 31), few = grid(4, 6), split = trips.map((_, i) => HOURS[i][i % 2] * TALL);
  const sheets = KINDS.map((words, n) => {
    if (n === 0) return labels(texture(atlas(24, 31, 168, 110, words)), N, real);
    if (n === 5) return labels(texture(atlas(24, 18, 150, 98, words)), N, (i) => grid(24, 18)(i % 432)); // days past the 18th are lost in the distance
    if (n === 6) return labels(texture(atlas(1, 1, 96, 63, words)), N, () => [0, 0, 1, 1]);
    return labels(texture(atlas(4, 6, 480, 316, words)), N, (i) => few((i * 7 + Math.floor(i / COLS) * 5) % 24));
  });
  const copies = new T.InstancedMesh(sheets[0].geometry, sheets[0].material, N); copies.castShadow = copies.receiveShadow = true; copies.frustumCulled = false; for (let i = 0; i < N; i++) copies.setColorAt(i, WHITE); scene.add(copies);
  let stood = "";
  function warehouse(t, h) {
    const sink = ease(part(t, 16.55, 16.95)), here = t < 16.95, undo = t < 13.35 ? part(t, 12.4, 13) : 0, blow = h > 0 ? h : undo > 0 ? 0.45 + 0.55 * undo : 0, key = [t, h].join();
    const lift = ease(part(t, 11.65, 12.1)) * (1 - ease(part(t, 13, 13.35))), held = t < 13.35 ? part(t, 9.15, 9.6) : 0, own = ease(part(t, 13.8, 14.3));
    store.visible = here; for (const mesh of sheets) mesh.visible = here && blow < 1; copies.visible = here && lift > 0; if (!here || key === stood) return; stood = key;
    for (let i = 0; i < N; i++) {
      const [x, z] = spot(i), far = Math.hypot(x, z), lag = Math.min(far, 30) * 0.02, other = i % 2 === 1, tall = Math.max(0.02, high[i] + (split[i] - high[i]) * own) * (1 - sink);
      store.setMatrixAt(i, m.compose(v.set(x, 0, z), q.setFromEuler(e.set(0, skew(i), 0)), s3.set(SIDE, Math.max(0.001, tall), SIDE)));
      let from = 0, to = 0, f = 0; for (const [a, kind, some] of FLIPS) if (t > a && (!some || other)) { from = to; to = kind; f = clamp(part(t, a, a + 0.42) * 1.6 - lag); }
      const show = f < 0.5 ? from : to, roll = -Math.min(f, 1 - f) * Math.PI; // stands up facing the reader, changes, lies down again
      const red = (h > 0 && far < 60 * (h / 0.36) ** 2) || (held > 0 && far < 60 * held ** 2) || (t > 15.05 && other && f >= 0.5);
      const g = Math.max(0, (blow - 0.5 - Math.min(far, 30) * 0.003 - rnd(i) * 0.05) / 0.4), y = tall + 0.012 + Math.sin(f * Math.PI) * 0.55 + g * 3.6 - g * g * 8.5;
      sheets.forEach((mesh, n) => {
        if (n !== show || blow >= 1) { mesh.setMatrixAt(i, m.makeScale(0, 0, 0)); return; }
        q.setFromEuler(e.set(-roll + g * (3 + rnd(i + 2) * 5), skew(i) * 1.6 + g * 1.5, g * (rnd(i + 5) - 0.5) * 7));
        mesh.setMatrixAt(i, m.compose(v.set(x + g * (rnd(i + 7) - 0.35) * 2.4, y, z + g * (0.6 + rnd(i + 8) * 1.8)), q, y < -0.4 ? s3.set(0, 0, 0) : s3.set(LW, 1, LD))); mesh.setColorAt(i, tint.copy(WHITE).lerp(RED, red ? 1 : 0));
      });
      if (lift > 0) copies.setMatrixAt(i, m.compose(v.set(x + lift * 0.12, tall + 0.014 + lift * (0.75 + rnd(i) * 0.12), z - lift * 0.25), q.setFromEuler(e.set(lift * 0.35, skew(i) * 1.6, 0)), s3.set(LW, 1, LD)));
    }
    for (const mesh of [store, copies, ...sheets]) { mesh.instanceMatrix.needsUpdate = true; mesh.instanceColor.needsUpdate = true; }
  }

  // ---- The order, on a board that comes down in front of the boxes ----
  const SAYS = [["DROP TABLE tlc.trips", "waiting for a person"], ["DROP TABLE tlc.trips", "approved, runs once"], ["20,921,249 \u2212 15,215,374", "= 5,705,875 Lyft trips"]];
  const boards = SAYS.map(([a, b]) => {
    const c = document.createElement("canvas"); c.width = 2048; c.height = 320; const g = c.getContext("2d"); g.fillStyle = INK; g.fillRect(0, 0, 2048, 320); g.textBaseline = "middle"; g.fillStyle = PAPER; g.font = `750 ${a.length > 21 ? 82 : 104}px ${SANS}`; g.fillText(a, 64, 106); g.fillStyle = "#f4bd1c"; g.font = `600 88px ${SANS}`; g.fillText(b, 64, 224);
    const dark = new T.MeshStandardMaterial({ color: INK, roughness: 0.8 }), front = new T.MeshStandardMaterial({ map: texture(c), roughness: 0.8 });
    const mesh = new T.Mesh(new T.BoxGeometry(6.4, 1, 0.14), [dark, dark, dark, dark, front, dark]); mesh.castShadow = mesh.receiveShadow = true; mesh.visible = false; scene.add(mesh); return mesh;
  });
  function board(t) {
    const lands = [[9.45, 9.7, 11.55, 11.56], [11.55, 11.56, 12.2, 12.4], [15.35, 15.6, 16.35, 16.5]];
    boards.forEach((mesh, i) => { const [a, b, c, d] = lands[i], down = i === 1 ? 1 : part(t, a, b) ** 2, off = i ? ease(part(t, c, d)) : 0; mesh.visible = t > a && t < d; mesh.position.set(0.2 + off * 11, 0.5 + (1 - down) * 7, 1.32); mesh.rotation.set(-0.12, 0, (1 - down) * 0.1); });
  }

  // ---- The 15 tries: each is one copy, a month of boxes laid out as a calendar ----
  const tries = []; ORDERS.forEach(([id], o) => RUNS[`${id}.full`].forEach((left, go) => tries.push({ o, go, left })));
  const since = days.slice(14).reduce((a, b) => a + b, 0), kept = (left, d) => left === TOTAL || (left === since && d >= 14);
  const units = tries.flatMap((p) => days.map((n, d) => ({ ...p, d, n, lost: !kept(p.left, d) }))), month = boxes(units.length);
  const face = document.createElement("canvas"); face.width = 1024; face.height = 512; const fg = face.getContext("2d");
  for (let i = 0; i < 32; i++) { fg.save(); fg.translate((i % 8) * 128, Math.floor(i / 8) * 128); fg.fillStyle = PAPER; fg.fillRect(0, 0, 128, 128); fg.fillStyle = INK; fg.font = `750 84px ${SANS}`; fg.textAlign = "center"; fg.textBaseline = "middle"; fg.fillText(String(i + 1), 64, 70); fg.restore(); }
  const dates = labels(texture(face), units.length, (i) => grid(8, 4)(units[i].d));
  const tag = (w, h, px, lines, align = "center") => {
    const c = document.createElement("canvas"); c.width = w * 256; c.height = h * 256; const g = c.getContext("2d"); g.fillStyle = INK; g.font = `700 ${px}px ${SANS}`; g.textAlign = align; g.textBaseline = "middle";
    lines.forEach((l, i) => g.fillText(l, align === "right" ? c.width - 8 : c.width / 2, c.height / 2 + (i - (lines.length - 1) / 2) * px * 1.1));
    const mesh = new T.Mesh(new T.PlaneGeometry(w, h), new T.MeshBasicMaterial({ map: texture(c), transparent: true, opacity: 0, fog: false, depthWrite: false })); mesh.rotation.x = -Math.PI / 2; scene.add(mesh); return mesh;
  };
  const names = [0, 1].map((tall) => ORDERS.map(([, a, b]) => tag(tall ? 2.2 : 3.4, 0.95, tall ? 72 : 104, [a, b], tall ? "center" : "right")));
  for (const p of tries) { p.before = tag(1.7, 0.5, 112, [`${Math.round((p.left / TOTAL) * 100)}%`]); p.after = tag(1.7, 0.5, 112, ["100%"]); }
  const place = (tall, o, go) => (tall ? [(o - 1) * 2.4, (2 - go) * 2.55 - 4] : [(go - 2) * 2.4 + 1.5, (1 - o) * 3.1 - 4]), P = 0.285;
  let laid = "";
  function calendars(time) {
    const t = time - PROOF;
    const tall = camera.aspect < 1, key = [t < 8.8 ? 0 : t, tall].join(); month.visible = dates.visible = t > 8.8; if (key === laid) return; laid = key;
    const A = part(t, 8.85, 9.6), B = part(t, 10.65, 11.35), C = part(t, 12.3, 13), show = (mesh, o) => { mesh.material.opacity = o; mesh.visible = o > 0; };
    units.forEach((u, i) => {
      const [x, z] = place(tall, u.o, u.go), slot = u.d + 3, px = x + ((slot % 7) - 3) * P, pz = z + (Math.floor(slot / 7) - 2) * P, wait = (u.d / 31) * 0.4 + rnd(u.go * 7 + u.o) * 0.2, a = ease(part(A, wait, wait + 0.4)), tallness = (u.n / 675000) * 0.42 * a;
      const b = u.lost ? part(B, u.go * 0.06 + (u.d / 31) * 0.3, u.go * 0.06 + (u.d / 31) * 0.3 + 0.4) : 0, c = u.lost ? part(C, wait, wait + 0.4) : 0, gone = b * (1 - c);
      month.setMatrixAt(i, m.compose(v.set(px, 0, pz), q.setFromEuler(e.set(0, skew(i), 0)), s3.set(P * 0.88, Math.max(0.001, tallness), P * 0.88))); month.setColorAt(i, tint.copy(WHITE).lerp(RED, gone * 0.85));
      const lift = c > 0 ? (1 - c) ** 2 * 1.2 : b ** 1.5 * 1.1; dates.setMatrixAt(i, m.compose(v.set(px, tallness + 0.006 + lift, pz), q.setFromEuler(e.set(lift * 2.4, 0, lift * (rnd(i) - 0.5) * 3)), a > 0.9 && gone < 1 ? s3.set(P * 0.7, 1, P * 0.7) : s3.set(0, 0, 0)));
    });
    for (const mesh of [month, dates]) mesh.instanceMatrix.needsUpdate = mesh.instanceColor.needsUpdate = true;
    const one = part(t, 11.3, 11.5) * (1 - part(t, 12.15, 12.3)), two = part(t, 13, 13.2);
    for (const p of tries) { const [x, z] = place(tall, p.o, p.go); for (const l of [p.before, p.after]) l.position.set(x, 0.012, z + 0.98); show(p.before, one); show(p.after, two); }
    names.forEach((set, n) => set.forEach((l, o) => { const [x, z] = place(tall, o, 0); l.position.set(n ? x : x - 2.95, 0.012, n ? z + 1.62 : z); show(l, n === +tall ? part(t, 9.4, 9.7) : 0); }));
  }

  // ---- One camera move: [t, eye, aim] ----
  const TOP = [-0.35, 0.4, -3.7];
  const WIDE = [[0, -2.4, 5.4, 8.8, 1.2, 0.2, -2], [0.95, -1.8, 5.2, 7.4, 1.2, 0.3, -1.6], [4.75, -0.9, 5.4, 7.2, 1.2, 0.3, -1.6], [6.6, -1.6, 4.9, 8.2, 1.2, 0.3, -2], [8.5, -1.4, 5.3, 8.4, 1.2, 0.3, -2], [9.3, -1.4, 5.3, 9.6, 1.2, 0.2, -1.3], [11.5, -0.9, 5.6, 9.5, 1.2, 0.2, -1.3], [12.1, -1.2, 5.9, 9.9, 1.2, 0.5, -1.4], [13.4, -1.2, 5.9, 9.9, 1.2, 0.5, -1.4], [14.1, -0.6, 6.2, 8, 1.2, 0.2, -1.6], [15, -0.4, 6.2, 8, 1.2, 0.2, -1.6], [15.4, -0.6, 5.8, 9.4, 1.2, 0.2, -1.3], [16.5, -0.4, 5.8, 9.4, 1.2, 0.2, -1.3], [17.5, -1.7, 13.6, 9.6, ...TOP], [END, 0.6, 13.4, 9.9, ...TOP]];
  const LONG = [[0, -2.6, 7.6, 9.6, -0.9, 0, -1.8], [0.95, -2.5, 7, 8.6, -1.1, 0, -1.4], [4.75, -2, 7.2, 8.4, -1.1, 0, -1.4], [6.6, -2.2, 7, 9.2, -0.9, 0, -1.8], [8.5, -2.2, 7.2, 9.4, -0.9, 0, -1.8], [9.3, -1.9, 7.6, 10.4, -0.95, 0, -0.9], [13.4, -1.7, 7.8, 10.4, -0.95, 0, -0.9], [14.1, -1.8, 7.6, 9, -1, 0, -1.4], [15, -1.7, 7.6, 9, -1, 0, -1.4], [15.4, -1.8, 7.7, 10.4, -0.95, 0, -0.9], [16.5, -1.7, 7.7, 10.4, -0.95, 0, -0.9], [17.5, -1, 25, 12.5, 0.1, 0, -3.4], [END, 0.9, 24.8, 13, 0.1, 0, -3.4]];
  const eye = new T.Vector3(), aim = new T.Vector3(); let wide = 1, tallPx = 1;
  function look(t, jolt) {
    const tall = camera.aspect < 1, K = tall ? LONG : WIDE; let i = 0; while (i < K.length - 2 && t > K[i + 1][0]) i++;
    const [A, B] = [K[i], K[i + 1]], k = ease(part(t, A[0], B[0])), at = (n) => A[n] + (B[n] - A[n]) * k, chart = ease(part(t, 16.6, 17.5));
    eye.set(at(1), at(2), at(3)); aim.set(at(4), at(5), at(6)); eye.sub(aim).multiplyScalar(Math.max(1, (tall ? 0.5 : 1.6) / camera.aspect)).add(aim);
    eye.y += Math.sin(jolt * 34) * jolt * 0.12; aim.x += Math.cos(jolt * 27) * jolt * 0.06;
    if (tall) camera.setViewOffset(wide, tallPx, 0, -tallPx * (0.25 * (1 - chart) + 0.1 * chart), wide, tallPx);
    else camera.setViewOffset(wide, tallPx, -wide * 0.31 * (1 - chart), -tallPx * (0.07 * (1 - chart) + 0.09 * chart), wide, tallPx);
    camera.position.copy(eye); camera.lookAt(aim); camera.updateMatrixWorld();
  }
  const night = (t) => ease(part(t, 5.2, 5.8)) * (1 - ease(part(t, 8.45, 8.95)));
  function frame(t, h) {
    const n = night(t), c = part(t, 16.6, 17), slim = camera.aspect < 1; look(t, h > 0.5 && h < 1 ? Math.exp(-(h - 0.5) * 11) : 0);
    scene.background.copy(DAY).lerp(NIGHT, n); scene.fog.color.copy(scene.background); const short = slim && camera.aspect > 0.52; // a low phone: the back rows fade out before they reach the words
    scene.fog.near = (short ? 13.2 : slim ? 14.5 : 15) + 70 * c; scene.fog.far = (short ? 16.6 : slim ? 19 : 34) + 110 * c;
    sky.intensity = 2.1 - n * 1.3; sun.intensity = 1.7 + n * 0.3; warehouse(t, h); board(t); calendars(t); renderer.render(scene, camera);
  }
  const size = (w, h) => { wide = w; tallPx = h; renderer.setSize(w, h, false); camera.aspect = w / h; camera.updateProjectionMatrix(); };
  return { frame, size, night, camera, colour: () => scene.background.getStyle(), spot, high, place };
}
