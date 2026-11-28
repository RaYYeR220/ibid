import { useEffect, useRef, useState, type ReactNode } from "react";
import { FieldEngine, wordsPerDot } from "./engine";
import { loadField, sampleField, type FieldModel } from "./model";
import { tint } from "../lib/narrators";
import { navigate } from "../router";
import { useReducedMotion } from "../components/reveal";

const LOAD_TIMEOUT_MS = 5000;

function dotLine(k: number, sample: boolean): string {
  if (sample) return "Each dot stands for a word a family told Ibid";
  return k === 1 ? "Each dot is a word the family told Ibid" : `Each dot is ${k} words the family told Ibid`;
}

export function MemoryField({ children }: { children: ReactNode }) {
  const hero = useRef<HTMLElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const pins = useRef<HTMLDivElement>(null);
  const stack = useRef<HTMLDivElement>(null);
  const [model, setModel] = useState<FieldModel | null>(null);
  const reduced = useReducedMotion();

  useEffect(() => {
    const ac = new AbortController();
    const timer = window.setTimeout(() => ac.abort(), LOAD_TIMEOUT_MS);
    loadField(ac.signal)
      .then((m) => setModel(m ?? sampleField()))
      .catch(() => setModel(sampleField()))
      .finally(() => clearTimeout(timer));
    return () => {
      clearTimeout(timer);
      ac.abort();
    };
  }, []);

  useEffect(() => {
    if (!model || !hero.current || !canvas.current || !pins.current || !stack.current) return;
    let engine: FieldEngine | null = null;
    let gone = false;
    const ready = document.fonts?.ready ?? Promise.resolve();
    ready.then(() => {
      if (gone) return;
      engine = new FieldEngine(hero.current!, canvas.current!, pins.current!, stack.current!, model, {
        reduced,
        onOpen: (id) => navigate(`/story/${id}`),
      });
    });
    return () => {
      gone = true;
      engine?.destroy();
    };
  }, [model, reduced]);

  const kD = model ? wordsPerDot(model, false) : 1;
  const kM = model ? wordsPerDot(model, true) : 1;
  const live = model?.source === "live";

  return (
    <section className="hero" ref={hero} aria-label="Ibid">
      <canvas ref={canvas} aria-hidden="true" />
      <div className="scrim" aria-hidden="true" />
      <div className="pins" ref={pins} aria-hidden="true" />
      <div className="stack" ref={stack}>
        {children}
      </div>
      {model && (
        <>
          <div className="legend" aria-hidden="true">
            <span className="lt">
              <span className="d">{dotLine(kD, !live)}</span>
              <span className="m">{dotLine(kM, !live)}</span>
            </span>
            {model.narrators.slice(0, 4).map((n) => (
              <span key={n} className="nm">
                <i style={{ background: tint(n) }} />
                {n}
              </span>
            ))}
            {model.hasGuests && (
              <span className="nm">
                <i style={{ background: tint("guest") }} />
                guests
              </span>
            )}
            <span className="nm">
              <i style={{ background: "var(--v)" }} />
              new telling
            </span>
          </div>
          <div className="legend2" aria-hidden="true">
            {live
              ? "From the Hallorans' archive and the guestbook · layout is illustrative, not embeddings · hover a story"
              : "Sample archive: the live one did not load · layout is illustrative, not embeddings"}
          </div>
          {live && (
            <ul className="sr-only" aria-label="Stories in the field">
              {model.stories
                .filter((s) => s.storyId)
                .map((s) => (
                  <li key={s.key}>
                    <a href={`/story/${s.storyId}`}>{s.title}</a>
                  </li>
                ))}
            </ul>
          )}
        </>
      )}
    </section>
  );
}
