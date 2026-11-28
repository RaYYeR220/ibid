// The memory field: every dot is a word (or a few words) a family told Ibid, clustered by story and tinted
// by narrator. A new telling arrives, fans out to its nearest candidate stories, and either merges (Jev is
// sure) or stops at the edge and asks the family. Positions are a layout, not embeddings.
import type { Arrival, FieldModel, FieldStory } from "./model";
import { tint } from "../lib/narrators";

type Pt = { x: number; y: number };
type Rect = { l: number; t: number; r: number; b: number };
type Dot = { key: string; who: string; ox: number; oy: number; ph: number; ph2: number; f: number; rad: number; a: number; px: number; py: number };
type Cluster = { x: number; y: number; r: number };
type Lane = { from: Pt; stage: Pt; cands: string[] };
type Frame = {
  pos: Pt | null;
  lines: { key: string; x2: number; y2: number; alpha: number; width: number; dashed: boolean; tgt: boolean }[];
  trail: Pt[];
  ring: number;
  label: number;
  plab: number;
  note: number;
  burst: number;
  hot: string[];
  Sg: Pt;
  end: Pt;
  /** past its flight in: labels stay at the stage from here on */
  settled: boolean;
};

const V = "#7b61ff";
const V3 = "#a998ff";
const GUEST = tint("guest");
const LOOP = 24.5;
const A0 = 0.4;
const B0 = 12.0;
const T_KEY = B0 + 8.6; // still frame for reduced motion: first telling merged, second waiting on the family

export const BUDGET = { desktop: 700, mobile: 380 };

export function wordsPerDot(model: FieldModel, mobile: boolean): number {
  const total = model.stories.reduce((n, s) => n + s.tellings.reduce((m, t) => m + t.words, 0), 0);
  return Math.max(1, Math.ceil(total / (mobile ? BUDGET.mobile : BUDGET.desktop)));
}

const esc = (s: string) =>
  s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);

// Slots as fractions of the hero, roomiest first. Desktop keeps clear of the centred type; on phones the
// stories sit in the band under it (y is a fraction of that band).
const SLOTS_D: [number, number][] = [
  [0.872, 0.535], [0.12, 0.255], [0.11, 0.565], [0.87, 0.205], [0.13, 0.865],
  [0.345, 0.905], [0.615, 0.915], [0.355, 0.135], [0.655, 0.13], [0.885, 0.865],
];
const SLOTS_M: [number, number][] = [
  [0.76, 0.42], [0.17, 0.22], [0.46, 0.2], [0.5, 0.72], [0.16, 0.74], [0.82, 0.84], [0.88, 0.12],
];

export type FieldOptions = {
  reduced: boolean;
  onOpen: (storyId: number) => void;
  onHover?: (key: string | null) => void;
};

export class FieldEngine {
  private ctx: CanvasRenderingContext2D;
  private layer = document.createElement("canvas");
  private lx = this.layer.getContext("2d")!;
  private grid: HTMLCanvasElement | null = null;
  private W = 0;
  private H = 0;
  private DPR = 1;
  private S = 1;
  private mobile = false;
  private KO: Rect[] = [];
  private C: Record<string, Cluster> = {};
  private dots: Dot[] = [];
  private newDots: Dot[] = [];
  private lanes: Lane[] = [];
  private seed = 7;
  private shown: FieldStory[] = [];
  private byKey: Record<string, FieldStory> = {};
  private pinEl: Record<string, HTMLDivElement & { _R?: Rect; _hot?: boolean; _m?: boolean; _t?: boolean }> = {};
  private arrEl!: HTMLDivElement & { _h?: string; _off?: { dx: number; dy: number } | null };
  private plabEl!: HTMLDivElement & { _h?: string };
  private noteEl!: HTMLDivElement & { _R?: Rect | null; _W?: number };
  private tipEl!: HTMLDivElement;
  private mx = -9999;
  private my = -9999;
  private hover: string | null = null;
  private merged = false;
  private raf = 0;
  private t0 = performance.now();
  private visible = true;
  private ro: ResizeObserver | null = null;
  private io: IntersectionObserver | null = null;
  private rz = 0;
  private dead = false;

  constructor(
    private hero: HTMLElement,
    private cv: HTMLCanvasElement,
    private pins: HTMLElement,
    private stack: HTMLElement,
    private model: FieldModel,
    private opts: FieldOptions,
  ) {
    this.ctx = cv.getContext("2d")!;
    hero.addEventListener("pointermove", this.onMove);
    hero.addEventListener("pointerleave", this.onLeave);
    hero.addEventListener("click", this.onClick);
    this.layout();
    this.ro = new ResizeObserver(() => {
      clearTimeout(this.rz);
      this.rz = window.setTimeout(() => {
        if (this.dead) return;
        this.layout();
        if (opts.reduced) this.draw(T_KEY);
      }, 150);
    });
    this.ro.observe(hero);
    this.io = new IntersectionObserver(([e]) => {
      this.visible = e.isIntersecting;
      if (this.visible && !opts.reduced && !this.raf) this.raf = requestAnimationFrame(this.frame);
    });
    this.io.observe(hero);
    if (opts.reduced) this.draw(T_KEY);
    else this.raf = requestAnimationFrame(this.frame);
  }

  destroy(): void {
    this.dead = true;
    cancelAnimationFrame(this.raf);
    clearTimeout(this.rz);
    this.ro?.disconnect();
    this.io?.disconnect();
    this.hero.removeEventListener("pointermove", this.onMove);
    this.hero.removeEventListener("pointerleave", this.onLeave);
    this.hero.removeEventListener("click", this.onClick);
    this.pins.textContent = "";
  }

  private frame = (now: number) => {
    this.raf = 0;
    if (this.dead) return;
    if (this.visible && !document.hidden) this.draw((now - this.t0) / 1000);
    if (this.visible) this.raf = requestAnimationFrame(this.frame);
  };

  // ---------- random ----------
  private rnd = () => {
    this.seed |= 0;
    this.seed = (this.seed + 0x6d2b79f5) | 0;
    let t = Math.imul(this.seed ^ (this.seed >>> 15), 1 | this.seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  private gauss = () => {
    let u = 0;
    let v = 0;
    while (!u) u = this.rnd();
    while (!v) v = this.rnd();
    return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v);
  };
  private mkDot(key: string, who: string, ox: number, oy: number): Dot {
    const r = this.rnd;
    return { key, who, ox, oy, ph: r() * 6.28, ph2: r() * 6.28, f: 0.25 + r() * 0.35, rad: 1.25 + r() * 1.35, a: 0.6 + r() * 0.4, px: 0, py: 0 };
  }

  private arrivingFor(key: string): Arrival | undefined {
    return this.model.arrivals.find((a) => a.merge && a.target === key);
  }

  // ---------- layout ----------
  private layout(): void {
    const hr = this.hero.getBoundingClientRect();
    const W = (this.W = hr.width);
    const H = (this.H = hr.height);
    this.DPR = Math.min(2, window.devicePixelRatio || 1);
    this.cv.width = Math.round(W * this.DPR);
    this.cv.height = Math.round(H * this.DPR);
    this.ctx.setTransform(this.DPR, 0, 0, this.DPR, 0, 0);
    this.mobile = W < 760;
    this.S = this.mobile ? 0.6 : Math.max(0.9, Math.min(1.3, Math.min(W / 1440, H / 900)));
    const S = this.S;
    // keep-out = the actual text lines and buttons of the centred stack, not its box
    const KO: Rect[] = (this.KO = []);
    const pad = (q: DOMRect): Rect => ({ l: q.left - hr.left - 12, t: q.top - hr.top - 8, r: q.right - hr.left + 12, b: q.bottom - hr.top + 8 });
    this.stack.querySelectorAll("h1,.sub,.proof,.label").forEach((el) => {
      const rg = document.createRange();
      rg.selectNodeContents(el);
      [...rg.getClientRects()].forEach((q) => KO.push(pad(q)));
    });
    this.stack.querySelectorAll(".ctas > *").forEach((el) => KO.push(pad(el.getBoundingClientRect())));
    const stackBottom = Math.max(0, ...KO.map((k) => k.b));

    const kDesk = wordsPerDot(this.model, false);
    const k = wordsPerDot(this.model, this.mobile);
    const slots = this.mobile ? SLOTS_M : SLOTS_D;
    const targets = new Set(this.model.arrivals.map((a) => a.target));
    const words = (s: FieldStory) => s.tellings.reduce((n, t) => n + t.words, 0);
    const order = [...this.model.stories].sort((a, b) => Number(targets.has(b.key)) - Number(targets.has(a.key)) || words(b) - words(a));
    this.shown = order.slice(0, slots.length);
    this.byKey = Object.fromEntries(this.shown.map((s) => [s.key, s]));
    const bandTop = this.mobile ? stackBottom + 34 : 0;
    const bandH = this.mobile ? Math.max(220, H - bandTop - 72) : H;
    // on wide screens the field keeps to a centred frame, so the stories stay near the type
    const FW = this.mobile ? W : Math.min(W, Math.max(1440, H * 1.45));
    const fx0 = (W - FW) / 2;

    this.seed = 7;
    this.dots = [];
    this.C = {};
    this.shown.forEach((s, i) => {
      const [fx, fy] = slots[i];
      const size = Math.max(0.55, Math.min(1.55, Math.sqrt(words(s) / kDesk / 57)));
      const R = 74 * size * S;
      const c: Cluster = { x: fx0 + fx * FW, y: this.mobile ? bandTop + fy * bandH : fy * H, r: R };
      this.C[s.key] = c;
      const arriving = this.arrivingFor(s.key);
      const base = arriving ? s.tellings.slice(0, -1) : s.tellings;
      base.forEach((t) => {
        const n = Math.max(3, Math.round(t.words / k));
        const ang = this.rnd() * Math.PI * 2;
        const off = R * 0.26;
        const cx = Math.cos(ang) * off;
        const cy = Math.sin(ang) * off;
        const who = s.guest ? "guest" : t.who;
        for (let j = 0; j < n; j++) {
          const gx = this.gauss();
          const gy = this.gauss();
          const kk = Math.min(1, 2.2 / Math.hypot(gx, gy) || 1);
          this.dots.push(this.mkDot(s.key, who, cx + gx * kk * R * 0.36, cy + gy * kk * R * 0.36));
        }
      });
    });

    // faint surface grid, drawn once
    this.layer.width = this.cv.width;
    this.layer.height = this.cv.height;
    const grid = (this.grid = document.createElement("canvas"));
    grid.width = this.cv.width;
    grid.height = this.cv.height;
    const g = grid.getContext("2d")!;
    g.setTransform(this.DPR, 0, 0, this.DPR, 0, 0);
    const P = this.mobile ? 16 : 20;
    const cl = Object.values(this.C);
    for (let y = P / 2; y < H; y += P)
      for (let x = P / 2; x < W; x += P) {
        let inf = 0;
        cl.forEach((c) => {
          const d = Math.hypot(x - c.x, y - c.y) / (c.r * 1.35);
          inf += Math.exp(-d * d);
        });
        inf = Math.min(1, inf);
        g.fillStyle = `rgba(200,190,235,${0.1 + inf * 0.17})`;
        g.beginPath();
        g.arc(x, y, 0.75 + inf * 0.45, 0, 6.283);
        g.fill();
      }
    g.setLineDash([2, 5]);
    g.lineWidth = 1;
    cl.forEach((c) => {
      g.strokeStyle = "rgba(200,190,235,.13)";
      g.beginPath();
      g.arc(c.x, c.y, c.r * 1.08, 0, 6.283);
      g.stroke();
    });
    g.setLineDash([]);

    this.buildLanes();
    this.buildPins();
    this.buildNewDots(k);
  }

  private buildNewDots(k: number): void {
    const a = this.model.arrivals.find((x) => x.merge && this.C[x.target]);
    this.newDots = [];
    if (!a) return;
    const c = this.C[a.target];
    const s = this.byKey[a.target];
    const who = s?.guest ? "guest" : a.who;
    this.seed = 99;
    const n = Math.max(6, Math.round(a.words / k));
    for (let i = 0; i < n; i++) this.newDots.push(this.mkDot(a.target, who, this.gauss() * c.r * 0.27 - c.r * 0.18, this.gauss() * c.r * 0.27 + c.r * 0.12));
  }

  /** Where each arrival waits (the stage) and where it enters from: off the nearest edge, clear of the type. */
  private buildLanes(): void {
    const { W, H } = this;
    const used: Pt[] = [];
    this.lanes = this.model.arrivals.map((a) => {
      const c = this.C[a.target];
      if (!c) return { from: { x: -999, y: -999 }, stage: { x: -999, y: -999 }, cands: [] };
      const out = Math.atan2(c.y - H / 2, c.x - W / 2);
      const d = c.r + (this.mobile ? 62 : a.merge ? 96 : 120) * this.S;
      const tries = [0, -0.5, 0.5, -1, 1, -1.5, 1.5, -2, 2, 2.6, -2.6, Math.PI];
      let stage: Pt | null = null;
      for (const off of tries) {
        const ang = out + off;
        const p = { x: c.x + Math.cos(ang) * d, y: c.y + Math.sin(ang) * d };
        if (p.x < 30 || p.x > W - 30 || p.y < 84 || p.y > H - 48) continue;
        if (this.KO.some((k) => p.x > k.l - 18 && p.x < k.r + 18 && p.y > k.t - 18 && p.y < k.b + 18)) continue;
        if (Object.entries(this.C).some(([key, o]) => key !== a.target && Math.hypot(p.x - o.x, p.y - o.y) < o.r + 22)) continue;
        if (used.some((u) => Math.hypot(p.x - u.x, p.y - u.y) < 90)) continue;
        stage = p;
        break;
      }
      stage ??= { x: Math.min(W - 40, c.x + d), y: c.y };
      used.push(stage);
      // enter from beyond the edge, along the line target -> stage
      const dx = stage.x - c.x;
      const dy = stage.y - c.y;
      const len = Math.hypot(dx, dy) || 1;
      const ux = dx / len;
      const uy = dy / len;
      let tt = 0;
      const from = { x: stage.x, y: stage.y };
      while (tt < 4000 && from.x > -30 && from.x < W + 30 && from.y > -30 && from.y < H + 30) {
        tt += 10;
        from.x = stage.x + ux * tt;
        from.y = stage.y + uy * tt;
      }
      const cands = [
        a.target,
        ...Object.entries(this.C)
          .filter(([key]) => key !== a.target)
          .sort(([, p], [, q]) => Math.hypot(p.x - stage!.x, p.y - stage!.y) - Math.hypot(q.x - stage!.x, q.y - stage!.y))
          .slice(0, 4)
          .map(([key]) => key),
      ];
      // the target grows second, so the fan does not give the answer away with its first line
      cands.splice(0, 1);
      cands.splice(Math.min(cands.length, 1), 0, a.target);
      return { from, stage, cands };
    });
  }

  // ---------- DOM overlays ----------
  private pinText(s: FieldStory, extra: number): string {
    const arriving = this.arrivingFor(s.key) ? 1 : 0;
    const n = s.tellings.length - arriving + extra;
    const who = new Set(s.tellings.slice(0, s.tellings.length - arriving + extra).map((t) => t.who)).size;
    const right = s.guest ? "guest" : who > 1 ? `${who} narrators` : `${n} ${n === 1 ? "telling" : "tellings"}`;
    return `<b>${esc(s.title)}</b> <span class="n">· ${right}</span><span class="tag">merged</span>`;
  }

  private buildPins(): void {
    this.pins.textContent = "";
    this.pinEl = {};
    const targets = new Set(this.model.arrivals.map((a) => a.target));
    this.shown.forEach((s) => {
      const el = document.createElement("div") as HTMLDivElement & { _R?: Rect };
      el.className = "pin";
      el.innerHTML = this.pinText(s, 0);
      if (this.mobile && !targets.has(s.key) && !s.guest) el.classList.add("mhide");
      this.pins.appendChild(el);
      this.pinEl[s.key] = el;
    });
    this.arrEl = Object.assign(document.createElement("div"), { className: "arr" });
    this.plabEl = Object.assign(document.createElement("div"), { className: "plab" });
    this.noteEl = Object.assign(document.createElement("div"), { className: "note" });
    const ask = this.model.arrivals.find((a) => !a.merge);
    if (ask) this.noteEl.innerHTML = `<b>p ${ask.p.toFixed(2)} · not sure, so it asks the family</b><code>- [ ] ${esc(ask.prompt ?? "")}</code>`;
    this.tipEl = Object.assign(document.createElement("div"), { className: "tip" });
    this.pins.append(this.arrEl, this.plabEl, this.noteEl, this.tipEl);
    this.placePins();
  }

  /** The first candidate spot that stays clear of the type, the given rects and the edges; failing that, the
   *  one (pulled inside the hero) that covers the least of them. */
  private spot(w: number, h: number, ax: number, ay: number, cands: [(w: number) => number, (h: number) => number][], avoid: Rect[] = []): Rect {
    const area = (a: Rect, b: Rect) => Math.max(0, Math.min(a.r, b.r) - Math.max(a.l, b.l)) * Math.max(0, Math.min(a.b, b.b) - Math.max(a.t, b.t));
    const top = this.mobile ? 64 : 76;
    let best: Rect | null = null;
    let bestCost = Infinity;
    for (const [dx, dy] of cands) {
      const x0 = ax + dx(w);
      const y0 = ay + dy(h);
      const x = Math.max(8, Math.min(this.W - w - 8, x0));
      const y = Math.max(top, Math.min(this.H - 40 - h, y0));
      const R = { l: x, t: y, r: x + w, b: y + h };
      const cost = this.KO.reduce((n, k) => n + 4 * area(R, k), 0) + avoid.reduce((n, a) => n + area(R, a), 0) + Math.abs(x - x0) * h + Math.abs(y - y0) * w;
      if (cost === 0) return R;
      if (cost < bestCost) {
        bestCost = cost;
        best = R;
      }
    }
    return best!;
  }

  private place(el: HTMLElement, R: Rect): void {
    el.style.transform = `translate(${Math.round(R.l)}px,${Math.round(R.t)}px)`;
  }

  private placePins(): void {
    const placed: Rect[] = [];
    this.shown.forEach((s) => {
      const c = this.C[s.key];
      const el = this.pinEl[s.key];
      if (el.classList.contains("mhide") && getComputedStyle(el).display === "none") return;
      const R = this.spot(el.offsetWidth, el.offsetHeight, c.x, c.y, [
        [() => c.r * 0.35, (h) => -c.r - h - 4],
        [(w) => -w / 2, (h) => -c.r - h - 6],
        [(w) => -w + c.r * 0.2, (h) => -c.r - h - 4],
        [() => c.r + 10, (h) => -h / 2],
        [(w) => -w - c.r - 10, (h) => -h / 2],
        [(w) => -w / 2, () => c.r + 6],
      ], placed);
      el._R = R;
      placed.push(R);
      this.place(el, R);
    });
  }

  // ---------- pointer ----------
  private nearest(x: number, y: number): string | null {
    let best: string | null = null;
    let bd = 1e9;
    for (const s of this.shown) {
      const c = this.C[s.key];
      const d = Math.hypot(x - c.x, y - c.y);
      if (d < c.r + 30 && d < bd) {
        bd = d;
        best = s.key;
      }
    }
    return best;
  }

  private onMove = (e: PointerEvent) => {
    const r = this.hero.getBoundingClientRect();
    this.mx = e.clientX - r.left;
    this.my = e.clientY - r.top;
    const over = (e.target as HTMLElement).closest(".stack > *");
    this.setHover(over ? null : this.nearest(this.mx, this.my));
  };
  private onLeave = () => {
    this.mx = this.my = -9999;
    this.setHover(null);
  };
  private onClick = (e: MouseEvent) => {
    if ((e.target as HTMLElement).closest("a,button")) return;
    const key = this.hover;
    const id = key ? this.byKey[key]?.storyId : null;
    if (id) this.opts.onOpen(id);
  };

  private setHover(key: string | null): void {
    if (key === this.hover) return;
    this.hover = key;
    this.opts.onHover?.(key);
    const clickable = !!(key && this.byKey[key]?.storyId);
    this.hero.style.cursor = clickable ? "pointer" : "";
    this.shown.forEach((s) => this.pinEl[s.key].classList.toggle("dim", !!key && s.key !== key));
    if (!key) {
      this.tipEl.classList.remove("on");
      if (this.opts.reduced) this.draw(T_KEY);
      return;
    }
    const s = this.byKey[key];
    const c = this.C[key];
    const arriving = this.arrivingFor(key) && !this.merged ? 1 : 0;
    const tells = s.tellings.slice(0, s.tellings.length - arriving);
    const per: Record<string, number> = {};
    tells.forEach((t) => (per[t.who] = (per[t.who] ?? 0) + 1));
    const who = Object.entries(per).map(([w, n]) => `${esc(w)} ×${n}`).join(", ");
    const last = tells[tells.length - 1]?.when;
    const lines = [
      `${tells.length} ${tells.length === 1 ? "telling" : "tellings"}${s.guest ? " · a guest's story" : ` · ${who}`}`,
      last ? `Last told ${esc(last)}` : "",
      s.twoVersions ? "Two versions, both kept" : "",
      s.footnotes ? `${s.footnotes} ${s.footnotes === 1 ? "footnote" : "footnotes"} from the record` : "",
      s.storyId ? `<span class="go">Open the story</span>` : "",
    ].filter(Boolean);
    this.tipEl.innerHTML = `<b>${esc(s.title)}</b>${lines.join("<br>")}`;
    const R = this.spot(this.tipEl.offsetWidth, this.tipEl.offsetHeight, c.x, c.y, [
      [() => c.r + 14, (h) => -h / 2],
      [(w) => -w - c.r - 14, (h) => -h / 2],
      [(w) => -w / 2, (h) => -c.r - h - 34],
      [(w) => -w / 2, () => c.r + 10],
    ]);
    this.place(this.tipEl, R);
    this.tipEl.classList.add("on");
    if (this.opts.reduced) this.draw(T_KEY);
  }

  // ---------- timeline ----------
  private arrivalAt(a: Arrival, lane: Lane, u: number): Frame {
    const clamp01 = (t: number) => Math.min(1, Math.max(0, t));
    const ease = (t: number) => 1 - Math.pow(1 - clamp01(t), 3);
    const easeIO = (t: number) => {
      t = clamp01(t);
      return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
    };
    const lerp = (p: number, q: number, t: number) => p + (q - p) * t;
    const bez = (p: Pt, q: Pt, t: number): Pt => {
      const cx = lerp(p.x, q.x, 0.5) + (q.y - p.y) * 0.18;
      const cy = lerp(p.y, q.y, 0.5) - (q.x - p.x) * 0.18;
      const v = 1 - t;
      return { x: v * v * p.x + 2 * v * t * cx + t * t * q.x, y: v * v * p.y + 2 * v * t * cy + t * t * q.y };
    };
    const E = lane.from;
    const Sg = lane.stage;
    const tc = this.C[a.target];
    const dist = Math.hypot(tc.x - Sg.x, tc.y - Sg.y) || 1;
    const stop = a.merge ? 0 : (tc.r * 0.92 + 14) / dist;
    const end = { x: lerp(tc.x, Sg.x, stop), y: lerp(tc.y, Sg.y, stop) };
    const o: Frame = { pos: null, lines: [], trail: [], ring: 0, label: 0, plab: 0, note: 0, burst: -1, hot: [], Sg, end, settled: u >= 1.8 };
    if (u < 0) return o;
    o.pos = bez(E, Sg, ease(u / 1.8));
    if (u < 1.95) for (let k = 1; k <= 10; k++) o.trail.push(bez(E, Sg, ease((u - k * 0.045) / 1.8)));
    o.label = u > 0.8 && u < 9.9 ? 1 : 0;
    lane.cands.forEach((key, i) => {
      const c = this.C[key];
      if (!c) return;
      const grow = ease((u - 2.1 - i * 0.12) / 0.7);
      let alpha = 0.5;
      let width = 1;
      const isT = key === a.target;
      if (!isT) alpha *= 1 - clamp01((u - 3.8 - i * 0.12) / 0.6);
      else {
        const k = clamp01((u - 3.8) / 0.6);
        width = lerp(1, a.merge ? 1.8 : 1.2, k);
        alpha = lerp(0.5, 0.95, k);
        if (a.merge) alpha *= 1 - clamp01((u - 6.4) / 0.9);
      }
      if (u > 2.1 && alpha > 0.01)
        o.lines.push({ key, x2: lerp(Sg.x, isT ? end.x : c.x, grow), y2: lerp(Sg.y, isT ? end.y : c.y, grow), alpha, width, dashed: isT && !a.merge && u > 3.8, tgt: isT });
      if (u > 2.2 && u < 4.5 + (isT ? 5.5 : 0)) o.hot.push(key);
    });
    o.plab = u > 4.1 && u < (a.merge ? 7.2 : 6.3) ? 1 : 0;
    if (u > 5.2) {
      const k = easeIO((u - 5.2) / 1.1);
      o.pos = { x: lerp(Sg.x, end.x, k), y: lerp(Sg.y, end.y, k) };
      if (a.merge && u > 6.3) {
        o.burst = clamp01((u - 6.3) / 1.5);
        o.pos = null;
      }
      if (!a.merge && u > 6.3) {
        o.ring = 1;
        o.note = u < 10.4 ? 1 : 0;
      }
    }
    return o;
  }

  private draw(T: number): void {
    const { ctx, W, H } = this;
    const RM = this.opts.reduced;
    const lt = RM ? T_KEY : T % LOOP;
    const t = T;
    const clamp01 = (v: number) => Math.min(1, Math.max(0, v));
    ctx.clearRect(0, 0, W, H);
    let g = 1;
    if (!RM) {
      if (lt > LOOP - 1.0) g = 1 - clamp01((lt - (LOOP - 1.0)) / 0.7);
      else if (lt < 0.6) g = clamp01(lt / 0.6);
    }
    ctx.globalAlpha = 1;
    if (this.grid) ctx.drawImage(this.grid, 0, 0, W, H);
    const arr = this.model.arrivals.slice(0, 2);
    const frames = arr.map((a, i) => (this.C[a.target] ? this.arrivalAt(a, this.lanes[i], lt - (i === 0 ? A0 : B0)) : null));
    const mi = arr.findIndex((a) => a.merge);
    const mf = mi >= 0 ? frames[mi] : null;
    const merged = !!mf && mf.burst >= 0;
    this.merged = merged;
    const live = frames.filter((f): f is Frame => !!f);

    // fan-out hairlines on their own layer, so they pass behind the headline instead of through it
    if (live.some((f) => f.lines.length)) {
      const lx = this.lx;
      lx.setTransform(1, 0, 0, 1, 0, 0);
      lx.clearRect(0, 0, this.layer.width, this.layer.height);
      lx.setTransform(this.DPR, 0, 0, this.DPR, 0, 0);
      live.forEach((f) =>
        f.lines.forEach((l) => {
          lx.save();
          lx.globalAlpha = l.alpha * g;
          lx.strokeStyle = l.tgt ? V3 : "#a69dbb";
          lx.lineWidth = l.width;
          if (l.dashed) lx.setLineDash([4, 5]);
          lx.beginPath();
          lx.moveTo(f.Sg.x, f.Sg.y);
          lx.lineTo(l.x2, l.y2);
          lx.stroke();
          lx.fillStyle = l.tgt ? V3 : "#a69dbb";
          lx.beginPath();
          lx.arc(l.x2, l.y2, 1.8, 0, 6.283);
          lx.fill();
          lx.restore();
        }),
      );
      lx.save();
      lx.globalCompositeOperation = "destination-out";
      lx.fillStyle = "#000";
      this.KO.forEach((k) => lx.fillRect(k.l, k.t, k.r - k.l, k.b - k.t));
      lx.restore();
      ctx.globalAlpha = 1;
      ctx.drawImage(this.layer, 0, 0, W, H);
    }
    const hotSet = new Set(live.flatMap((f) => f.hot));
    for (const d of this.dots) this.drawDot(d, t, g, hotSet);
    if (merged && mf) {
      const k = mf.burst;
      const since = lt - (A0 + 6.3);
      // a new telling arrives violet and settles into its narrator's tint
      const col = this.mix(V3, this.colour(this.newDots[0]?.who ?? "guest"), clamp01((since - 2.5) / 4));
      const e = 1 - Math.pow(1 - clamp01(k), 3);
      for (const d of this.newDots) this.drawDot(d, t, g * Math.min(1, k * 1.8), hotSet, { k: e, col });
    }
    live.forEach((f) => {
      if (!f.pos) return;
      f.trail.forEach((p, i) => {
        ctx.globalAlpha = g * 0.4 * (1 - i / 10);
        ctx.fillStyle = V;
        ctx.beginPath();
        ctx.arc(p.x, p.y, 2.6 * (1 - i / 12), 0, 6.283);
        ctx.fill();
      });
      const glow = ctx.createRadialGradient(f.pos.x, f.pos.y, 0, f.pos.x, f.pos.y, 22);
      glow.addColorStop(0, "rgba(123,97,255,.38)");
      glow.addColorStop(1, "rgba(123,97,255,0)");
      ctx.globalAlpha = g;
      ctx.fillStyle = glow;
      ctx.beginPath();
      ctx.arc(f.pos.x, f.pos.y, 22, 0, 6.283);
      ctx.fill();
      ctx.fillStyle = "#e4deff";
      ctx.beginPath();
      ctx.arc(f.pos.x, f.pos.y, 4.4, 0, 6.283);
      ctx.fill();
      ctx.strokeStyle = V;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.arc(f.pos.x, f.pos.y, 7, 0, 6.283);
      ctx.stroke();
      if (f.ring) {
        const pr = 14 + (RM ? 2 : Math.sin(t * 2.4) * 2.5);
        ctx.setLineDash([3, 4]);
        ctx.strokeStyle = V3;
        ctx.beginPath();
        ctx.arc(f.pos.x, f.pos.y, pr, 0, 6.283);
        ctx.stroke();
        ctx.setLineDash([]);
      }
      ctx.globalAlpha = 1;
    });

    // ---- DOM overlays ----
    this.shown.forEach((s) => {
      const on = hotSet.has(s.key) || this.hover === s.key;
      const el = this.pinEl[s.key];
      if (el._hot !== on) {
        el.classList.toggle("hot", on);
        el._hot = on;
      }
      el.style.opacity = String(g);
    });
    if (mi >= 0) {
      const tk = arr[mi].target;
      const fp = this.pinEl[tk];
      const s = this.byKey[tk];
      const tag = merged && lt < B0 - 0.6;
      if (fp && s && (fp._m !== merged || fp._t !== tag)) {
        fp.innerHTML = this.pinText(s, merged ? 1 : 0);
        fp.classList.toggle("merged", tag);
        fp._m = merged;
        fp._t = tag;
        this.placePins();
      }
    }
    const avoid: Rect[] = [];
    const lerp = (p: number, q: number, k: number) => p + (q - p) * k;
    // the p label rides the winning line
    const pi = frames[1]?.plab ? 1 : frames[0]?.plab ? 0 : -1;
    if (pi >= 0) {
      const f = frames[pi]!;
      const a = arr[pi];
      const txt = a.merge ? `p ${a.p.toFixed(2)} · same story` : `p ${a.p.toFixed(2)} · not sure`;
      if (this.plabEl._h !== txt) {
        this.plabEl.textContent = txt;
        this.plabEl._h = txt;
        this.plabEl.classList.toggle("ask", !a.merge);
      }
      const k = a.merge ? 0.5 : 0.42;
      const x = lerp(f.Sg.x, f.end.x, k);
      const y = lerp(f.Sg.y, f.end.y, k);
      const w = this.plabEl.offsetWidth;
      const h = this.plabEl.offsetHeight;
      const R = { l: x - w / 2, t: y - h / 2, r: x + w / 2, b: y + h / 2 };
      this.place(this.plabEl, R);
      avoid.push(R);
      this.plabEl.style.opacity = String(g);
    } else this.plabEl.style.opacity = "0";
    // the arrival's label: an offset chosen once at the stage point, then it rides with the dot
    // once the family's question shows, it speaks for that arrival and the arrival's own label steps aside
    const labelled = (i: number) => !!frames[i]?.pos && !!frames[i]!.label && !(frames[i]!.note && !arr[i].merge);
    const li = labelled(1) ? 1 : labelled(0) ? 0 : -1;
    if (li >= 0) {
      const f = frames[li]!;
      const a = arr[li];
      const head = ["new telling", a.who, a.when].filter(Boolean).map(esc).join(" · ");
      const txt = `<span class="k">${head}</span>${a.quote ? `<br><span class="qt">${esc(a.quote)}</span>` : ""}`;
      if (this.arrEl._h !== txt) {
        this.arrEl.innerHTML = txt;
        this.arrEl._h = txt;
        this.arrEl._off = null;
      }
      if (!this.arrEl._off) {
        const AROUND = (gap: number): [(w: number) => number, (h: number) => number][] => [
          [(w) => -w / 2, (h) => -h - gap], [() => 14, (h) => -h - gap * 0.6], [() => gap, (h) => -h / 2], [() => 14, () => gap * 0.6],
          [(w) => -w / 2, () => gap], [(w) => -w - gap, (h) => -h / 2], [(w) => -w + 14, (h) => -h - gap * 0.6], [(w) => -w + 14, () => gap * 0.6],
        ];
        const pinsR = this.shown.map((s) => this.pinEl[s.key]._R).filter((r): r is Rect => !!r);
        const R = this.spot(this.arrEl.offsetWidth, this.arrEl.offsetHeight, f.Sg.x, f.Sg.y, AROUND(20), [...avoid, ...pinsR]);
        this.arrEl._off = { dx: R.l - f.Sg.x, dy: R.t - f.Sg.y };
      }
      const anchor = f.settled ? f.Sg : f.pos!;
      const R = { l: anchor.x + this.arrEl._off.dx, t: anchor.y + this.arrEl._off.dy, r: 0, b: 0 };
      R.r = R.l + this.arrEl.offsetWidth;
      R.b = R.t + this.arrEl.offsetHeight;
      this.place(this.arrEl, R);
      avoid.push(R);
      this.arrEl.style.opacity = String(g);
    } else this.arrEl.style.opacity = "0";
    const ni = frames.findIndex((f, i) => f && !arr[i].merge && f.note);
    if (ni >= 0) {
      const f = frames[ni]!;
      if (!this.noteEl._R || this.noteEl._W !== W) {
        const c = this.C[arr[ni].target];
        const below: [(w: number) => number, (h: number) => number][] = [
          [(w) => -w / 2, () => 26], [(w) => -w + 30, () => 26], [(w) => -w - 26, (h) => -h / 2], [() => 26, (h) => -h / 2],
          [(w) => -w - 26, () => 20], [(w) => -w + 30, () => 70], [(w) => -w / 2, () => 70], [(w) => -w / 2, (h) => -h - 26],
        ];
        const tp = this.pinEl[arr[ni].target]?._R;
        this.noteEl._R = this.spot(this.noteEl.offsetWidth, this.noteEl.offsetHeight, f.end.x, f.end.y, below, [
          ...avoid,
          ...(tp ? [tp] : []),
          { l: c.x - c.r * 0.8, t: c.y - c.r * 0.8, r: c.x + c.r * 0.8, b: c.y + c.r * 0.8 },
        ]);
        this.noteEl._W = W;
      }
      this.place(this.noteEl, this.noteEl._R);
      this.noteEl.style.opacity = String(g);
    } else {
      this.noteEl.style.opacity = "0";
      this.noteEl._R = null;
    }
  }

  private colour(who: string): string {
    return who === "guest" ? GUEST : tint(who);
  }

  private drawDot(d: Dot, t: number, g: number, hotSet: Set<string>, nw?: { k: number; col: string }): void {
    const { ctx } = this;
    const RM = this.opts.reduced;
    const c = this.C[d.key];
    let ox = d.ox;
    let oy = d.oy;
    if (nw) {
      ox *= nw.k;
      oy *= nw.k;
    }
    let x = c.x + ox + (RM ? 0 : Math.sin(t * d.f + d.ph) * 2.2);
    let y = c.y + oy + (RM ? 0 : Math.cos(t * d.f * 0.8 + d.ph2) * 2.2);
    const ddx = x - this.mx;
    const ddy = y - this.my;
    const dd = Math.hypot(ddx, ddy);
    const push = dd < 90 ? (1 - dd / 90) * 12 : 0;
    d.px += ((dd ? (ddx / dd) * push : 0) - d.px) * 0.12;
    d.py += ((dd ? (ddy / dd) * push : 0) - d.py) * 0.12;
    x += d.px;
    y += d.py;
    const hot = hotSet.has(d.key) || this.hover === d.key;
    const dim = this.hover && this.hover !== d.key ? 0.4 : 1;
    ctx.globalAlpha = g * (nw ? 0.95 : d.a * (hot ? 1 : 0.8)) * dim;
    ctx.fillStyle = nw ? nw.col : this.colour(d.who);
    ctx.beginPath();
    ctx.arc(x, y, d.rad * (hot ? 1.1 : 1), 0, 6.283);
    ctx.fill();
  }

  private mix(a: string, b: string, k: number): string {
    const pa = [1, 3, 5].map((i) => parseInt(a.substr(i, 2), 16));
    const pb = [1, 3, 5].map((i) => parseInt(b.substr(i, 2), 16));
    return `rgb(${pa.map((v, i) => Math.round(v + (pb[i] - v) * k)).join(",")})`;
  }
}
