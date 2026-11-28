const DAY = new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" });
const FULL = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
const TIME = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, timeZone: "UTC" });

function parse(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** "Sun 22 Nov" (call dates are shown in UTC so every viewer sees the same day). */
export function callDay(iso: string | null | undefined): string {
  const d = parse(iso);
  return d ? DAY.format(d).replace(",", "") : "";
}

export function fullDate(iso: string | null | undefined): string {
  const d = parse(iso);
  return d ? FULL.format(d) : "";
}

export function clock(iso: string | null | undefined): string {
  const d = parse(iso);
  return d ? `${TIME.format(d)} UTC` : "";
}

export function ago(unix: number | null | undefined, now = Date.now()): string {
  if (!unix) return "";
  const s = Math.max(0, Math.round(now / 1000 - unix));
  if (s < 60) return "just now";
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  if (h < 48) return `${h} h ago`;
  return `${Math.round(h / 24)} days ago`;
}

export function p2(p: number | null | undefined): string {
  return p == null ? "—" : p.toFixed(2);
}

export function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

export function familyTitle(slug: string, name: string): string {
  if (slug === "guestbook") return "The guestbook";
  return /s$/i.test(name) ? `The ${name}` : `The ${name}s`;
}
