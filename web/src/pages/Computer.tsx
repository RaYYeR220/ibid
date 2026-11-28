import { useEffect, useRef, useState } from "react";
import "../styles/app.css";
import { api, type Computer, type GatewayRow } from "../api";
import { Nav } from "../components/Nav";
import { Footer } from "../components/Footer";
import { useTitle } from "../router";
import { ago, clock } from "../lib/format";

const ROLE: Record<string, [string, string]> = {
  ollama: ["Brain", "open models for the call and the writing"],
  pinecone: ["Memory", "one namespace per family"],
  typesafe: ["Decisions", "Jev: a probability for every judgement"],
  apify: ["Research", "web pages and places"],
  box: ["Archive", "chapters, review.md and Book.pdf"],
  elevenlabs: ["Voice", "phone calls and this site's browser line"],
  flymachines: ["Alarm clock", "wakes the Sprite for the weekly call"],
};
const NAME: Record<string, string> = {
  ollama: "Ollama Cloud",
  pinecone: "Pinecone",
  typesafe: "TypeSafe Jev",
  apify: "Apify",
  box: "Box",
  elevenlabs: "ElevenLabs",
  flymachines: "Fly Machines",
};
const ORDER = ["ollama", "pinecone", "typesafe", "apify", "box", "elevenlabs", "flymachines"];
const LOG_POLL_MS = 6000;
const STATE_POLL_MS = 15000;

function rowKey(r: GatewayRow): string {
  return `${r.created_at}|${r.provider}|${r.method}|${r.path}`;
}

export function ComputerPage() {
  useTitle("The agent's computer · Ibid");
  const [state, setState] = useState<Computer | null>(null);
  const [stateErr, setStateErr] = useState(false);
  const [rows, setRows] = useState<GatewayRow[] | null>(null);
  const [fresh, setFresh] = useState<Set<string>>(new Set());
  const [pulse, setPulse] = useState<Record<string, number>>({});
  const seen = useRef<Set<string> | null>(null);

  useEffect(() => {
    let alive = true;
    let t1 = 0;
    let t2 = 0;
    const loadState = async () => {
      try {
        const c = await api.computer();
        if (alive) {
          setState(c);
          setStateErr(false);
        }
      } catch {
        if (alive) setStateErr(true);
      }
      if (alive) t1 = window.setTimeout(loadState, STATE_POLL_MS);
    };
    const loadLog = async () => {
      try {
        const r = await api.gateway(40);
        if (!alive) return;
        const keys = r.map(rowKey);
        if (seen.current) {
          const added = new Set(keys.filter((k) => !seen.current!.has(k)));
          if (added.size) {
            setFresh(added);
            const by: Record<string, number> = {};
            r.forEach((x) => added.has(rowKey(x)) && (by[x.provider] = Date.now()));
            setPulse((p) => ({ ...p, ...by }));
          }
        }
        seen.current = new Set(keys);
        setRows(r);
      } catch {
        if (alive) setRows((x) => x ?? []);
      }
      if (alive && !document.hidden) t2 = window.setTimeout(loadLog, LOG_POLL_MS);
      else if (alive) t2 = window.setTimeout(loadLog, LOG_POLL_MS * 3);
    };
    loadState();
    loadLog();
    return () => {
      alive = false;
      clearTimeout(t1);
      clearTimeout(t2);
    };
  }, []);

  const providers = state ? ORDER.filter((p) => state.providers.includes(p)).concat(state.providers.filter((p) => !ORDER.includes(p))) : [];
  const checkpoints = state ? (Array.isArray(state.checkpoints) ? state.checkpoints.length : state.checkpoints.count) : null;
  const jobs = state ? (state.jobs.queued_or_running ?? (state.jobs.by_status?.queued ?? 0) + (state.jobs.by_status?.running ?? 0)) : null;

  return (
    <>
      <Nav />
      <main id="main" className="page computer">
        <div className="wrap">
          <header className="comp-head">
            <h1 className="h-app">The agent's computer</h1>
            <p className="intro">
              Ibid lives on one Fly.io Sprite. It sleeps until a call or its alarm clock wakes it, does the work, saves a checkpoint, and goes
              back to sleep. Everything it remembers is on this box; none of its keys are.
            </p>
          </header>

          <dl className="vitals" aria-live="polite">
            <div>
              <dt>State</dt>
              <dd>
                {stateErr ? (
                  <span className="muted">not answering</span>
                ) : (
                  <span className="awake">
                    <i aria-hidden="true" />
                    {state ? "Awake" : "…"}
                  </span>
                )}
              </dd>
              <p>{stateErr ? "Reload in a moment." : "It woke up to serve this page."}</p>
            </div>
            <div>
              <dt>Last woken by the alarm clock</dt>
              <dd className="num">{state ? (state.last_wake_unix ? ago(state.last_wake_unix) : "not yet") : "…"}</dd>
              <p>Weekly calls start from here.</p>
            </div>
            <div>
              <dt>Checkpoints</dt>
              <dd className="num">{checkpoints ?? "…"}</dd>
              <p>Saved after every call and before big jobs.</p>
            </div>
            <div>
              <dt>Jobs queued or running</dt>
              <dd className="num">{jobs ?? "…"}</dd>
              <p>Ingest, research, chapters, the book.</p>
            </div>
            <div>
              <dt>Version</dt>
              <dd className="mono ver">{state?.version ?? "…"}</dd>
              <p>The commit this Sprite runs.</p>
            </div>
          </dl>

          <section className="box-sec" aria-labelledby="box-h">
            <h2 id="box-h" className="h-sec">
              What it talks to
            </h2>
            <p className="sec-note">Each connector has one job. Calls leave the Sprite without a key and pick one up at the gateway.</p>
            <Diagram providers={providers} pulse={pulse} />
            <ul className="prov-list">
              {providers.map((p) => (
                <li key={p}>
                  <b>{NAME[p] ?? p}</b>
                  <span>{ROLE[p] ? `${ROLE[p][0]} · ${ROLE[p][1]}` : "connected"}</span>
                </li>
              ))}
              {state && providers.length === 0 && <li className="muted">No connectors are linked yet.</li>}
            </ul>
          </section>

          <section className="log-sec" aria-labelledby="log-h">
            <div className="log-top">
              <div>
                <h2 id="log-h" className="h-sec">
                  Connector log
                </h2>
                <p className="sec-note">The latest calls this Sprite made, newest first. Updates every few seconds.</p>
              </div>
              <p className="keys">
                <KeyGlyph />
                Keys never on this box: every call goes through the Sprites gateway.
              </p>
            </div>
            {rows === null ? (
              <p className="loading">Reading the log…</p>
            ) : rows.length === 0 ? (
              <div className="empty">
                <p>No connector calls for the public families yet. They show up here as soon as someone talks to Ibid.</p>
              </div>
            ) : (
              <div className="table-scroll">
                <table className="ledger log">
                  <thead>
                    <tr>
                      <th scope="col">Time</th>
                      <th scope="col">Connector</th>
                      <th scope="col">Request</th>
                      <th scope="col" className="r">
                        Status
                      </th>
                      <th scope="col" className="r">
                        ms
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((r) => {
                      const k = rowKey(r);
                      return (
                        <tr key={k} className={fresh.has(k) ? "fresh" : undefined}>
                          <td className="mono dim">{clock(r.created_at)}</td>
                          <td>{NAME[r.provider] ?? r.provider}</td>
                          <td className="mono path">
                            <span className="m">{r.method}</span> {r.provider}/…{r.path}
                          </td>
                          <td className={`mono r ${r.status && r.status >= 400 ? "bad" : ""}`}>{r.status ?? "—"}</td>
                          <td className="mono r">{r.ms ?? "—"}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
            <p className="muted small">Public view: only calls made for the public families, with ids replaced by :id. Query strings are never stored.</p>
          </section>
        </div>
      </main>
      <Footer />
    </>
  );
}

function KeyGlyph() {
  return (
    <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.2">
      <circle cx="5" cy="8" r="3" />
      <path d="M8 8h7M12.5 8v2.5M14.5 8v2" />
    </svg>
  );
}

/** The Sprite, its gateway collar and the connectors; a line pulses when a new log row for it arrives. */
function Diagram({ providers, pulse }: { providers: string[]; pulse: Record<string, number> }) {
  const list = providers.length ? providers : ORDER;
  const W = 1000;
  const rowH = 38;
  const H = Math.max(250, list.length * rowH + 40);
  const box = { x: 40, y: H / 2 - 95, w: 330, h: 190 };
  const gx = box.x + box.w;
  const nodeX = 640;
  return (
    <div className="diagram">
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`The Sprite reaches ${list.map((p) => NAME[p] ?? p).join(", ")} through the Sprites gateway; no keys are stored on it.`}>
        <rect x={box.x} y={box.y} width={box.w} height={box.h} rx={2} fill="#1c1825" stroke="rgba(243,240,248,.16)" />
        <text x={box.x + 20} y={box.y + 30} className="t-strong">
          Sprite
        </text>
        <text x={box.x + 20} y={box.y + 50} className="t-dim">
          one per family · sleeps between calls
        </text>
        {[
          ["web", "FastAPI :8080"],
          ["worker", "SQLite job queue"],
        ].map(([a, b], i) => (
          <g key={a}>
            <rect x={box.x + 20} y={box.y + 72 + i * 46} width={196} height={34} rx={2} fill="#241f30" stroke="rgba(243,240,248,.09)" />
            <text x={box.x + 32} y={box.y + 94 + i * 46} className="t-mono">
              {a}
            </text>
            <text x={box.x + 96} y={box.y + 94 + i * 46} className="t-dim">
              {b}
            </text>
          </g>
        ))}
        <text x={box.x + 232} y={box.y + 94} className="t-dim">
          checkpoints
        </text>
        <text x={box.x + 232} y={box.y + 140} className="t-dim">
          no keys
        </text>
        {/* the gateway collar */}
        <rect x={gx - 4} y={box.y - 14} width={8} height={box.h + 28} fill="#4c38c2" />
        <text x={gx + 16} y={box.y - 22} className="t-v">
          Sprites gateway · holds the keys
        </text>
        {list.map((p, i) => {
          const y = 34 + i * rowH + (H - 40 - list.length * rowH) / 2 + rowH / 2;
          const path = `M ${gx + 4} ${H / 2} C ${gx + 140} ${H / 2}, ${nodeX - 150} ${y}, ${nodeX - 12} ${y}`;
          const hot = pulse[p];
          return (
            <g key={p}>
              <path d={path} fill="none" stroke="rgba(243,240,248,.16)" strokeWidth={1} />
              {hot && <path key={hot} d={path} fill="none" stroke="#a998ff" strokeWidth={1.6} className="pulse" pathLength={100} />}
              <circle cx={nodeX - 6} cy={y} r={3} fill={hot ? "#a998ff" : "#8f86a3"} />
              <text x={nodeX + 8} y={y + 4} className="t-strong sm">
                {NAME[p] ?? p}
              </text>
              <text x={nodeX + 150} y={y + 4} className="t-dim">
                {ROLE[p]?.[0] ?? ""}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}
