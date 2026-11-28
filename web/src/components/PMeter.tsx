/** A hairline from 0 to 1 with Jev's p on it; `zone` shades the band where Ibid asks instead of acting. */
export function PMeter({ p, zone, marks = [], label }: { p: number | null; zone?: [number, number]; marks?: number[]; label: string }) {
  const pct = (v: number) => `${Math.max(0, Math.min(1, v)) * 100}%`;
  return (
    <div className="pm" role="img" aria-label={label}>
      <span className="track" />
      {zone && <span className="zone" style={{ left: pct(zone[0]), width: pct(zone[1] - zone[0]) }} />}
      {marks.map((m) => (
        <span key={m} className="mark" style={{ left: pct(m) }} />
      ))}
      {p != null && <span className="val" style={{ left: pct(p) }} />}
    </div>
  );
}
