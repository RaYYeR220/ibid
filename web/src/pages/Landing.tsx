import { useEffect, useState } from "react";
import "../styles/landing.css";
import { api } from "../api";
import { MemoryField } from "../field/MemoryField";
import { Nav } from "../components/Nav";
import { Footer } from "../components/Footer";
import { useReveal } from "../components/reveal";
import { Link, useTitle } from "../router";
import { EVALS_URL, FICTIONAL_LINE, T } from "../lib/config";
import { tint } from "../lib/narrators";

type Zone = { from: number; to: number; label: string; hi?: boolean };

/** A 0..1 line with the product's thresholds on it. */
function Scale({ zones, ticks, label }: { zones: Zone[]; ticks: number[]; label: string }) {
  const X = (v: number) => v * 300;
  return (
    <div className="scale">
      <svg viewBox="0 0 300 46" role="img" aria-label={label}>
        {zones.map((z) => (
          <g key={z.label}>
            <rect x={X(z.from)} y={21} width={X(z.to - z.from)} height={6} fill={z.hi ? "rgba(123,97,255,.42)" : "rgba(243,240,248,.06)"} />
            <text className="z" x={X((z.from + z.to) / 2)} y={13} textAnchor="middle">
              {z.label}
            </text>
          </g>
        ))}
        <line x1={0} x2={300} y1={24} y2={24} stroke="rgba(243,240,248,.22)" strokeWidth={1} />
        {ticks.map((t) => (
          <g key={t}>
            <line x1={X(t)} x2={X(t)} y1={17} y2={31} stroke="#a998ff" strokeWidth={1} />
            <text x={X(t)} y={44} textAnchor="middle">
              {t.toFixed(2)}
            </text>
          </g>
        ))}
      </svg>
    </div>
  );
}

// ERA5 reanalysis via the Open-Meteo archive, Stroudsburg PA grid cell (41.019 N, 75.235 W, 134 m),
// daily totals 20-28 Nov 1971. Thanksgiving was Thu 25 Nov.
const RAIN_1971 = [
  { day: 20, mm: 0.1, snow: 0 },
  { day: 21, mm: 6.7, snow: 0 },
  { day: 22, mm: 0.7, snow: 0 },
  { day: 23, mm: 0.0, snow: 0 },
  { day: 24, mm: 10.1, snow: 0.56 },
  { day: 25, mm: 47.2, snow: 0 },
  { day: 26, mm: 0.0, snow: 0 },
  { day: 27, mm: 4.9, snow: 0 },
  { day: 28, mm: 0.0, snow: 0 },
];
const ERA5_URL =
  "https://archive-api.open-meteo.com/v1/archive?latitude=40.9865&longitude=-75.1946&start_date=1971-11-25&end_date=1971-11-25&daily=precipitation_sum,snowfall_sum,temperature_2m_max,temperature_2m_min&timezone=America/New_York";

function RainStrip() {
  const colW = 60;
  const per = 3;
  const gap = 9;
  const base = 186;
  return (
    <figure className="rain">
      <figcaption>Rain over Stroudsburg, 20–28 November 1971. One dot per millimetre.</figcaption>
      <svg viewBox={`0 0 ${RAIN_1971.length * colW} 214`} role="img" aria-label="Daily rain 20 to 28 November 1971: 47.2 mm on Thanksgiving, 25 November, with no snow that day.">
        {RAIN_1971.map((d, i) => {
          const n = Math.round(d.mm);
          const x0 = i * colW + colW / 2 - gap;
          const hi = d.day === 25;
          return (
            <g key={d.day}>
              <line x1={i * colW + 8} x2={(i + 1) * colW - 8} y1={base + 6} y2={base + 6} stroke="rgba(243,240,248,.14)" />
              {Array.from({ length: n }, (_, j) => (
                <circle key={j} cx={x0 + (j % per) * gap} cy={base - Math.floor(j / per) * gap} r={2.8} fill={hi ? "#a998ff" : "#8f86a3"} opacity={hi ? 1 : 0.75} />
              ))}
              {d.snow > 0 && (
                <g>
                  <circle cx={x0 + gap} cy={base - Math.ceil(n / per) * gap - 8} r={3} fill="none" stroke="#f3f0f8" strokeWidth={1} />
                  <text x={x0 + gap} y={base - Math.ceil(n / per) * gap - 20} textAnchor="middle">
                    snow {d.snow.toFixed(1)} cm
                  </text>
                </g>
              )}
              <text className={hi ? "hi" : undefined} x={i * colW + colW / 2} y={base + 22} textAnchor="middle">
                {d.day}
              </text>
              {hi && (
                <text className="lab" x={i * colW + colW / 2} y={base - Math.ceil(n / per) * gap - 4} textAnchor="middle">
                  47.2 mm · no snow
                </text>
              )}
            </g>
          );
        })}
      </svg>
    </figure>
  );
}

export function Landing() {
  useTitle("Ibid · keeps the stories your elders tell");
  useReveal();
  const [thanks, setThanks] = useState<number | null>(null);

  useEffect(() => {
    const ac = new AbortController();
    api
      .stories("hallorans", ac.signal)
      .then((rows) => setThanks(rows.find((r) => /thanksgiving/i.test(r.title))?.id ?? null))
      .catch(() => undefined);
    return () => ac.abort();
  }, []);

  return (
    <>
      <Nav over />
      <main id="main">
        <MemoryField>
          <h1 className="rv d1">It remembers what Grandma said last Sunday.</h1>
          <p className="sub rv d2">
            Ibid phones your family's elders every week, remembers every story, and asks for what was left out last
            time. Dates, weather and prices get a quiet footnote from the record, never a correction on the call.
          </p>
          <div className="ctas rv d3">
            <Link className="btn pri" href="/talk">
              <i />
              Talk to Ibid in your browser
            </Link>
            <Link className="btn sec" href="/family/hallorans">
              Meet the Hallorans
            </Link>
          </div>
          <p className="proof rv d4">Runs on one Fly.io Sprite · keys never on the box · open models via Ollama</p>
          <p className="label rv d4">{FICTIONAL_LINE}</p>
        </MemoryField>

        <section className="band" id="how" aria-labelledby="how-h">
          <div className="wrap">
            <h2 id="how-h" className="io">
              Every telling lands somewhere.
            </h2>
            <p className="lede io">
              Ibid checks each new telling against everything the family has already told it, and acts only when it
              is sure. Anything less becomes a one-line question for the family.
            </p>
            <div className="steps">
              <div className="step io">
                <div className="no">01</div>
                <h3>Calls</h3>
                <p>
                  Once a week, at the hour the family picked, Ibid phones each elder. It brings up what they told it
                  last time and steers toward the details nobody has told yet.
                </p>
                <Scale
                  label={`Wraps up the call when Jev puts the chance the narrator is ready to end at ${T.wrapUp} or more`}
                  zones={[
                    { from: 0, to: T.wrapUp, label: "keeps listening" },
                    { from: T.wrapUp, to: 1, label: "wraps up", hi: true },
                  ]}
                  ticks={[T.wrapUp]}
                />
              </div>
              <div className="step io">
                <div className="no">02</div>
                <h3>Remembers</h3>
                <p>
                  Each telling is weighed against the five nearest stories. Sure, it merges and keeps only what is new.
                  Unsure, it writes one line in the family's review.md.
                </p>
                <code>- [ ] Is this the same story as "The '55 flood"? (p=0.62)</code>
                <Scale
                  label={`New story below ${T.retellAsk}, ask the family from ${T.retellAsk} to ${T.retellAuto}, merge at ${T.retellAuto} or more`}
                  zones={[
                    { from: 0, to: T.retellAsk, label: "new story" },
                    { from: T.retellAsk, to: T.retellAuto, label: "asks" },
                    { from: T.retellAuto, to: 1, label: "merges", hi: true },
                  ]}
                  ticks={[T.retellAsk, T.retellAuto]}
                />
              </div>
              <div className="step io">
                <div className="no">03</div>
                <h3>Footnotes</h3>
                <p>
                  After the call, dates, weather and prices are looked up in public records. The footnote quotes the
                  source. On the call, Ibid never says a word about it.
                </p>
                <div className="scales">
                  <Scale
                    label={`A footnote says the record supports the narrator only at p ${T.verdictSupports} or more; below that it is context`}
                    zones={[
                      { from: 0, to: T.verdictSupports, label: "context" },
                      { from: T.verdictSupports, to: 1, label: "supports", hi: true },
                    ]}
                    ticks={[T.verdictSupports]}
                  />
                  <Scale
                    label={`A footnote says the record differs only at p ${T.verdictContradicts} or more; below that it is context`}
                    zones={[
                      { from: 0, to: T.verdictContradicts, label: "context" },
                      { from: T.verdictContradicts, to: 1, label: "differs", hi: true },
                    ]}
                    ticks={[T.verdictContradicts]}
                  />
                </div>
              </div>
            </div>
            <p className="foot-note io">
              <span>Thresholds are the product defaults; each decision is a probability from Jev, logged with the story.</span>
              <a className="tlink" href={EVALS_URL} rel="noopener">
                How well it works
              </a>
            </p>
          </div>
        </section>

        <section className="band" aria-labelledby="two-h">
          <div className="wrap">
            <h2 id="two-h" className="io">
              Two versions, both kept.
            </h2>
            <p className="lede io">
              Walt remembers Thanksgiving 1971 as snow. June remembers rain. Ibid corrects neither of them: the chapter
              keeps both, and the footnote carries the record.
            </p>
            <div className="versions">
              <div className="version io">
                <div className="who">
                  <span className="dot" style={{ background: tint("Walt") }} />
                  Walt, grandfather
                </div>
                <blockquote>
                  “Thanksgiving of seventy-one we got snowed in at June's mother's. Couldn't get the car up the hill.”
                  <sup>1</sup>
                </blockquote>
              </div>
              <div className="version io">
                <div className="who">
                  <span className="dot" style={{ background: tint("June") }} />
                  June, grandmother
                </div>
                <blockquote>“Thanksgiving seventy-one it rained so hard the power went out before the turkey was in.”</blockquote>
              </div>
            </div>
            <div className="record io">
              <div>
                <p className="fn">
                  <b>1</b>On 25 Nov 1971 ERA5 has 47.2 mm falling at 1–2 °C over Stroudsburg: rain in town, though there
                  may have been snow up the hill. Walt remembers snow; June remembers rain.
                </p>
                <p className="src">
                  <a className="tlink" href={ERA5_URL} rel="noopener">
                    ERA5 reanalysis, Open-Meteo archive
                  </a>{" "}
                  · grid cell 41.02 N, 75.24 W, 134 m · 0.0 cm of snow that day
                </p>
                <div className="kept">
                  <Link className="btn sec sm" href={thanks ? `/story/${thanks}` : "/family/hallorans"}>
                    Read the chapter
                  </Link>
                  <span style={{ color: "var(--ink-3)", fontSize: 13 }}>Walt and June are fictional. The weather is real.</span>
                </div>
              </div>
              <RainStrip />
            </div>
          </div>
        </section>
      </main>
      <Footer />
    </>
  );
}
