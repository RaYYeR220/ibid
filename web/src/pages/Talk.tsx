import { useCallback, useEffect, useRef, useState } from "react";
import type { Conversation as Conv } from "@elevenlabs/client";
import "../styles/app.css";
import "../styles/talk.css";
import { api, ApiError, type StoryRow } from "../api";
import { Nav } from "../components/Nav";
import { Footer } from "../components/Footer";
import { PMeter } from "../components/PMeter";
import { Link, useTitle } from "../router";
import { p2 } from "../lib/format";

/** The voice reads delivery cues like "[chuckle]" aloud as tone, not words; the transcript shows only words. */
const spoken = (text: string): string => text.replace(/\[[a-z][a-z '-]{0,24}\]\s*/gi, "").replace(/\s{2,}/g, " ").trim();
import { contentTokens, overlap } from "../lib/text";
import { T } from "../lib/config";

type Phase = "idle" | "mic" | "connecting" | "live" | "writing" | "written" | "slow" | "error";
type Turn = { role: "user" | "agent"; text: string };
type Steer = { at: number; next: string | null; choice: string | null; p: number | null; wrap: number | null };
type Problem = { title: string; body: string; retry: boolean };

const POLL_MS = 5000;
const WRITE_TIMEOUT_MS = 6 * 60 * 1000;
const CONSENT = "This call is recorded; what you share may appear on this public page and in a public book.";

function mmss(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function problemFor(e: unknown): Problem {
  if (e instanceof ApiError) {
    if (e.status === 429)
      return {
        title: "Ibid is busy right now",
        body: `A lot of people are talking to Ibid at once. Try again in ${e.retryAfter && e.retryAfter > 60 ? "a few minutes" : "a minute"}.`,
        retry: true,
      };
    if (e.status === 503 || e.status === 404)
      return {
        title: "The voice line isn't switched on yet",
        body: "The browser line opens once the voice agent is connected on the Sprite. Meanwhile, the Hallorans' archive shows what a call turns into.",
        retry: false,
      };
    if (e.status === 502)
      return { title: "Couldn't open the line", body: "The voice service didn't answer. Try again in a moment.", retry: true };
  }
  return { title: "Couldn't start the call", body: "Something went wrong opening the line. Try again in a moment.", retry: true };
}

export function Talk() {
  useTitle("Talk to Ibid");
  const [phase, setPhase] = useState<Phase>("idle");
  const [problem, setProblem] = useState<Problem | null>(null);
  const [mode, setMode] = useState<"listening" | "speaking">("listening");
  const [sseTurns, setSseTurns] = useState<Turn[]>([]);
  const [sdkTurns, setSdkTurns] = useState<Turn[]>([]);
  const [steers, setSteers] = useState<Steer[]>([]);
  const [liveFeed, setLiveFeed] = useState<"none" | "open" | "off">("none");
  const [storyId, setStoryId] = useState<number | null>(null);
  const [elapsed, setElapsed] = useState(0);
  const [endNote, setEndNote] = useState<string | null>(null);

  const conv = useRef<Conv | null>(null);
  const es = useRef<EventSource | null>(null);
  const ring = useRef<HTMLSpanElement>(null);
  const raf = useRef(0);
  const started = useRef(0);
  const baseline = useRef<Set<number> | null>(null);
  const heardSse = useRef<string[]>([]);
  const heardSdk = useRef<string[]>([]);
  // the caller's own words, from whichever feed has them (used to find their story afterwards)
  const heard = () => (heardSse.current.length ? heardSse.current : heardSdk.current);
  const poll = useRef(0);
  const tick = useRef(0);
  const ended = useRef(false);
  const alive = useRef(true);

  const stopLevel = () => {
    cancelAnimationFrame(raf.current);
    raf.current = 0;
    if (ring.current) ring.current.style.transform = "scale(1)";
  };

  const cleanup = useCallback(() => {
    stopLevel();
    clearInterval(tick.current);
    es.current?.close();
    es.current = null;
  }, []);

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      cleanup();
      clearTimeout(poll.current);
      const c = conv.current;
      conv.current = null;
      c?.endSession().catch(() => undefined);
    };
  }, [cleanup]);

  const waitForStory = useCallback(() => {
    const deadline = Date.now() + WRITE_TIMEOUT_MS;
    const known = baseline.current;
    const said = contentTokens(heard().join(" "));
    const check = async () => {
      if (!alive.current) return;
      try {
        const rows = await api.stories("guestbook");
        const fresh = known ? rows.filter((r: StoryRow) => !known.has(r.id)) : [];
        // several people may be calling at once: pick the new story that shares the caller's words
        let found: number | null = null;
        if (fresh.length && said.size) {
          const scored = await Promise.all(
            fresh.map(async (r) => {
              const s = await api.story(r.id).catch(() => null);
              return { id: r.id, score: s ? overlap(said, contentTokens(s.tellings.map((t) => t.text).join(" "))) : 0 };
            }),
          );
          const best = scored.sort((a, b) => b.score - a.score)[0];
          if (best && best.score > 0) found = best.id;
        } else if (fresh.length === 1) found = fresh[0].id;
        if (found != null) {
          setStoryId(found);
          setPhase("written");
          return;
        }
      } catch {
        /* keep waiting */
      }
      if (Date.now() > deadline) setPhase("slow");
      else poll.current = window.setTimeout(check, POLL_MS);
    };
    poll.current = window.setTimeout(check, POLL_MS);
  }, []);

  const onEnded = useCallback(
    (dropped: boolean) => {
      if (ended.current) return;
      ended.current = true;
      cleanup();
      conv.current = null;
      if (!alive.current) return;
      if (heard().length === 0) {
        setPhase("idle");
        setEndNote(
          dropped
            ? "The call dropped before Ibid heard a story. Start it again when you're ready."
            : "The call ended before Ibid heard a story, so there is nothing to write.",
        );
        return;
      }
      setPhase("writing");
      waitForStory();
    },
    [cleanup, waitForStory],
  );

  const openFeed = (ref: string) => {
    const src = new EventSource(`/api/calls/live?ref=${encodeURIComponent(ref)}`);
    es.current = src;
    let opened = false;
    src.onopen = () => {
      // a reconnect replays the call's recent events from the start, so start the lists over
      if (opened) {
        heardSse.current = [];
        setSseTurns([]);
        setSteers([]);
      }
      opened = true;
      setLiveFeed("open");
    };
    src.addEventListener("turn", (ev) => {
      try {
        const d = JSON.parse((ev as MessageEvent).data) as { role: string; text: string };
        const role = d.role === "user" ? "user" : "agent";
        if (role === "user") heardSse.current.push(d.text);
        const text = role === "agent" ? spoken(d.text) : d.text;
        if (!text) return;
        setSseTurns((t) => [...t, { role, text }]);
      } catch {
        /* ignore a malformed frame */
      }
    });
    src.addEventListener("steer", (ev) => {
      try {
        const d = JSON.parse((ev as MessageEvent).data) as { next_question: string | null; choice: string | null; choice_p: number | null; wrap_up_p: number | null };
        setSteers((s) => [...s, { at: started.current ? Date.now() - started.current : 0, next: d.next_question, choice: d.choice, p: d.choice_p, wrap: d.wrap_up_p }]);
      } catch {
        /* ignore */
      }
    });
    src.addEventListener("end", () => {
      src.close();
    });
    src.onerror = () => {
      if (src.readyState === EventSource.CLOSED) setLiveFeed((f) => (f === "open" ? f : "off"));
    };
  };

  const level = () => {
    const c = conv.current;
    if (c && ring.current) {
      const v = Math.min(1, Math.max(c.getInputVolume(), c.getOutputVolume()) * 1.6);
      ring.current.style.transform = `scale(${1 + v * 0.38})`;
      ring.current.style.opacity = String(0.25 + v * 0.75);
    }
    raf.current = requestAnimationFrame(level);
  };

  const start = async () => {
    setProblem(null);
    setEndNote(null);
    setSseTurns([]);
    setSdkTurns([]);
    setSteers([]);
    setStoryId(null);
    setLiveFeed("none");
    heardSse.current = [];
    heardSdk.current = [];
    ended.current = false;
    setPhase("mic");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      stream.getTracks().forEach((t) => t.stop());
    } catch (e) {
      const name = (e as DOMException)?.name;
      setProblem(
        name === "NotFoundError"
          ? { title: "No microphone found", body: "Plug in or switch on a microphone, then try again.", retry: true }
          : {
              title: "Ibid can't hear you yet",
              body: "Your browser blocked the microphone. Allow it for this site in the address bar's site settings, then try again.",
              retry: true,
            },
      );
      setPhase("error");
      return;
    }
    baseline.current = await api
      .stories("guestbook")
      .then((rows) => new Set(rows.map((r) => r.id)))
      .catch(() => null);
    setPhase("connecting");
    try {
      const session = await api.session();
      started.current = 0;
      const { Conversation } = await import("@elevenlabs/client");
      const c = await Conversation.startSession({
        signedUrl: session.signed_url,
        connectionType: "websocket",
        dynamicVariables: session.dynamic_variables,
        onConnect: () => {
          started.current = Date.now();
          setElapsed(0);
          tick.current = window.setInterval(() => setElapsed(Date.now() - started.current), 1000);
          setPhase("live");
        },
        onDisconnect: (d) => onEnded(d.reason === "error"),
        onError: (message) => {
          if (!started.current) {
            setProblem({ title: "Couldn't start the call", body: message || "The voice line refused the session. Try again in a moment.", retry: true });
            setPhase("error");
          }
        },
        onMessage: (m) => {
          const role = m.role === "user" || m.source === "user" ? "user" : "agent";
          if (!m.message?.trim()) return;
          if (role === "user") heardSdk.current.push(m.message);
          const text = role === "agent" ? spoken(m.message) : m.message;
          if (!text) return;
          setSdkTurns((t) => [...t, { role, text }]);
        },
        onModeChange: ({ mode: md }) => setMode(md),
      });
      if (!alive.current) {
        c.endSession().catch(() => undefined);
        return;
      }
      conv.current = c;
      if (session.call_ref) openFeed(session.call_ref);
      else setLiveFeed("off");
      raf.current = requestAnimationFrame(level);
    } catch (e) {
      cleanup();
      setProblem(problemFor(e));
      setPhase("error");
    }
  };

  const stop = async () => {
    const c = conv.current;
    if (!c) return;
    try {
      await c.endSession();
    } catch {
      onEnded(false);
    }
  };

  const busy = phase === "mic" || phase === "connecting";
  const live = phase === "live";
  const turns = sseTurns.length ? sseTurns : sdkTurns;

  const status =
    phase === "mic"
      ? "Asking for your microphone…"
      : phase === "connecting"
        ? "Opening the line…"
        : live
          ? mode === "speaking"
            ? "Ibid is talking"
            : "Listening"
          : "";

  return (
    <>
      <Nav />
      <main id="main" className="page talk">
        <div className="wrap">
          <header className="talk-head">
            <h1 className="h-app">Talk to Ibid</h1>
            <p className="intro">
              Tell it one story from your family: a flood, a first car, how two people met. When you hang up, Ibid writes it into the public guestbook
              and footnotes anything the record has something to say about.
            </p>
          </header>

          <section className="console" aria-label="The call">
            <div className="mic-col">
              <p className="consent">{CONSENT}</p>
              <div className={`mic-wrap ${live ? "on" : ""} ${mode === "speaking" && live ? "spk" : ""}`}>
                <span className="mic-ring" ref={ring} aria-hidden="true" />
                <button
                  type="button"
                  className="mic"
                  onClick={live ? stop : start}
                  disabled={busy || phase === "writing"}
                  aria-label={live ? "End the call with Ibid" : "Start a call with Ibid; this uses your microphone and the call is recorded"}
                >
                  <MicGlyph live={live} />
                </button>
              </div>
              <p className="mic-label" aria-live="polite">
                {live ? (
                  <>
                    <span>{status}</span>
                    <span className="mono">{mmss(elapsed)}</span>
                  </>
                ) : busy ? (
                  status
                ) : phase === "writing" || phase === "written" || phase === "slow" ? (
                  "Call ended"
                ) : (
                  "Start the call"
                )}
              </p>
              {live && (
                <button type="button" className="btn sec sm end" onClick={stop}>
                  End the call
                </button>
              )}
              {phase === "idle" && !endNote && <p className="hint">Ibid won't phone you back or remember you next time. Guests start with an empty memory.</p>}
              {endNote && <p className="hint">{endNote}</p>}
            </div>

            <div className="feed">
              {phase === "error" && problem && (
                <div className="problem" role="alert">
                  <h2>{problem.title}</h2>
                  <p>{problem.body}</p>
                  <div className="row">
                    {problem.retry && (
                      <button type="button" className="btn pri sm" onClick={start}>
                        <i />
                        Try again
                      </button>
                    )}
                    <Link className="btn sec sm" href="/family/hallorans">
                      Read the Hallorans' archive
                    </Link>
                  </div>
                </div>
              )}

              {(phase === "writing" || phase === "written" || phase === "slow") && (
                <div className={`writing ${phase}`} role="status">
                  {phase === "writing" && (
                    <>
                      <h2>
                        Writing your story<span className="ell" aria-hidden="true" />
                      </h2>
                      <p>Ibid is reading the call, checking it against the guestbook, and looking up any dates, weather or prices you mentioned.</p>
                    </>
                  )}
                  {phase === "written" && storyId && (
                    <>
                      <h2>Your story is in the guestbook.</h2>
                      <p>It keeps your words as you said them, with footnotes wherever the record had something to add.</p>
                      <div className="row">
                        <Link className="btn pri sm" href={`/story/${storyId}`}>
                          <i />
                          Read your story
                        </Link>
                        <Link className="btn sec sm" href="/family/guestbook">
                          See the guestbook
                        </Link>
                      </div>
                    </>
                  )}
                  {phase === "slow" && (
                    <>
                      <h2>Still writing.</h2>
                      <p>Longer calls take a little while. Your story will appear in the guestbook as soon as it is filed.</p>
                      <div className="row">
                        <Link className="btn sec sm" href="/family/guestbook">
                          Open the guestbook
                        </Link>
                      </div>
                    </>
                  )}
                </div>
              )}

              <div className="feed-grid">
                <section className="transcript" aria-labelledby="tr-h">
                  <h2 id="tr-h" className="h-rail">
                    Transcript
                  </h2>
                  {turns.length === 0 ? (
                    <p className="muted">{live ? "Say hello. Ibid opens the call, then follows your story." : "The conversation appears here as you talk."}</p>
                  ) : (
                    <ol className="turns" aria-live="polite">
                      {turns.map((t, i) => (
                        <li key={i} className={t.role}>
                          <span className="who">{t.role === "user" ? "You" : "Ibid"}</span>
                          <p>{t.text}</p>
                        </li>
                      ))}
                    </ol>
                  )}
                </section>

                <section className="deciding" aria-labelledby="dc-h">
                  <h2 id="dc-h" className="h-rail">
                    What Ibid is deciding
                  </h2>
                  <ol className="steers">
                    <li className="mem">
                      <span className="k">Memory</span>
                      <p>Nothing recalled. Guests start fresh: Ibid never brings up another caller's story.</p>
                    </li>
                    {steers.map((s, i) => (
                      <li key={i}>
                        <span className="k">
                          Jev · next question <span className="mono t">{mmss(s.at)}</span>
                        </span>
                        <p>{s.next ?? (s.choice === "stay" ? "Stay with the story" : "Keep following the caller")}</p>
                        <div className="pp">
                          <PMeter p={s.p} label={`p ${p2(s.p)}`} />
                          <span className="mono">p {p2(s.p)}</span>
                        </div>
                        {s.wrap != null && (
                          <div className="pp">
                            <span className="sub">Ready to end?</span>
                            <PMeter p={s.wrap} marks={[T.wrapUp]} label={`Ready to end p ${p2(s.wrap)}, wraps up at ${T.wrapUp}`} />
                            <span className="mono">p {p2(s.wrap)}</span>
                          </div>
                        )}
                      </li>
                    ))}
                  </ol>
                  {live && steers.length === 0 && liveFeed !== "off" && <p className="muted small">Decisions appear after your first few sentences.</p>}
                  {liveFeed === "off" && (live || phase === "writing") && (
                    <p className="muted small">Live decisions aren't available for this call; the transcript comes straight from the voice line.</p>
                  )}
                </section>
              </div>
            </div>
          </section>
        </div>
      </main>
      <Footer />
    </>
  );
}

function MicGlyph({ live }: { live: boolean }) {
  if (live)
    return (
      <svg width="30" height="30" viewBox="0 0 30 30" aria-hidden="true">
        <rect x="9" y="9" width="12" height="12" rx="1.5" fill="currentColor" />
      </svg>
    );
  return (
    <svg width="34" height="34" viewBox="0 0 34 34" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
      <rect x="12" y="4" width="10" height="17" rx="5" />
      <path d="M7.5 16.5a9.5 9.5 0 0 0 19 0M17 26v4" />
    </svg>
  );
}
