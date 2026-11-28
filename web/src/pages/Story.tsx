import { Fragment, useEffect, useMemo, useState } from "react";
import "../styles/app.css";
import { api, ApiError, type Claim, type Evidence, type Footnote, type Story } from "../api";
import { Nav } from "../components/Nav";
import { Footer } from "../components/Footer";
import { ActionChip, VerdictChip } from "../components/Chips";
import { Link, useTitle } from "../router";
import { callDay, familyTitle, fullDate, p2, plural } from "../lib/format";
import { tint } from "../lib/narrators";
import { contentTokens, overlap, sentenceSpans } from "../lib/text";
import { kindLabel, retellTarget } from "../lib/decisions";

type State = { kind: "loading" } | { kind: "missing" } | { kind: "error" } | { kind: "ok"; story: Story; label: string | null; famName: string };

export function StoryPage({ id }: { id: number }) {
  const [s, setS] = useState<State>({ kind: "loading" });
  useTitle(s.kind === "ok" ? `${s.story.title} · Ibid` : "Ibid");

  useEffect(() => {
    const ac = new AbortController();
    api
      .story(id, ac.signal)
      .then(async (story) => {
        const fam = await api.family(story.family, ac.signal).catch(() => null);
        setS({ kind: "ok", story, label: fam?.family.label ?? null, famName: fam?.family.name ?? story.family });
      })
      .catch((e) => {
        if (ac.signal.aborted) return;
        setS({ kind: e instanceof ApiError && e.status === 404 ? "missing" : "error" });
      });
    return () => ac.abort();
  }, [id]);

  return (
    <>
      <Nav />
      <main id="main" className="page">
        <div className="wrap">
          {s.kind === "loading" && <p className="loading">Opening the story…</p>}
          {s.kind === "missing" && (
            <div className="empty">
              <p>This story is not public, or it was folded into another one.</p>
              <p>
                <Link className="tlink" href="/family/hallorans">Back to the Hallorans</Link>
              </p>
            </div>
          )}
          {s.kind === "error" && (
            <div className="empty">
              <p>The archive did not answer. Reload the page in a moment.</p>
            </div>
          )}
          {s.kind === "ok" && <StoryView story={s.story} label={s.label} famName={s.famName} />}
        </div>
      </main>
      <Footer />
    </>
  );
}

type Mark = { n: number; f: Footnote; claim: Claim | undefined; ev: Evidence | null; t: number; end: number; who: string };

function build(story: Story) {
  const tellings = story.tellings.map((t) => {
    const spans = sentenceSpans(t.text);
    return { ...t, spans, toks: spans.map(([a, b]) => contentTokens(t.text.slice(a, b))) };
  });
  const claims = new Map(story.claims.map((c) => [c.id, c]));
  // footnote -> the sentence that best matches its claim (the book's own rule), numbered in reading order
  const seen: Record<number, number> = {};
  const raw = story.footnotes.map((f) => {
    const claim = claims.get(f.claim_id);
    const i = (seen[f.claim_id] = (seen[f.claim_id] ?? -1) + 1);
    const ev = claim?.evidence[i] ?? claim?.evidence[0] ?? null;
    const want = contentTokens(claim?.text ?? f.text);
    let best = { t: tellings.length - 1, s: Math.max(0, (tellings[tellings.length - 1]?.spans.length ?? 1) - 1), score: 0 };
    tellings.forEach((tl, ti) =>
      tl.toks.forEach((tk, si) => {
        const sc = overlap(want, tk);
        if (sc > best.score) best = { t: ti, s: si, score: sc };
      }),
    );
    const end = tellings[best.t]?.spans[best.s]?.[1] ?? 0;
    return { f, claim, ev, t: best.t, end, who: tellings[best.t]?.narrator ?? "" };
  });
  const marks: Mark[] = raw
    .sort((a, b) => a.t - b.t || a.end - b.end || a.f.id - b.f.id)
    .map((m, i) => ({ ...m, n: i + 1 }));

  // details new in a retelling -> the sentence that says it
  const fresh = new Map<number, Set<number>>();
  const freshList = new Map<number, string[]>();
  story.details.forEach((d) => {
    const want = contentTokens(d.text);
    let best = { t: -1, s: -1, score: 0 };
    tellings.forEach((tl, ti) => {
      if (ti === 0) return;
      tl.toks.forEach((tk, si) => {
        const sc = overlap(want, tk);
        if (sc > best.score) best = { t: ti, s: si, score: sc };
      });
    });
    const ti = best.score >= Math.min(2, want.size) && best.t > 0 ? best.t : tellings.length - 1;
    if (best.t > 0 && best.score >= Math.min(2, want.size)) {
      if (!fresh.has(best.t)) fresh.set(best.t, new Set());
      fresh.get(best.t)!.add(best.s);
    }
    if (!freshList.has(ti)) freshList.set(ti, []);
    freshList.get(ti)!.push(d.text);
  });
  return { tellings, marks, fresh, freshList };
}

/** Who said a version: the telling whose words it shares most. */
function teller(story: Story, version: string | null): string | null {
  if (!version) return null;
  const want = contentTokens(version);
  let best: { who: string | null; score: number } = { who: null, score: 0 };
  story.tellings.forEach((t) => {
    const sc = overlap(want, contentTokens(t.text));
    if (sc > best.score) best = { who: t.narrator, score: sc };
  });
  return best.who;
}

const STATUS: Record<string, string> = {
  pending: "Still being looked up.",
  skipped: "Nothing in the public record to cite.",
  error: "The lookup failed; Ibid will try again.",
  done: "Checked; nothing worth a footnote.",
};

const SOURCE: Record<string, string> = {
  era5: "ERA5 reanalysis",
  loc: "Chronicling America",
  loc_search: "Chronicling America search",
  web: "Web",
  places: "Google Maps",
  bls_cpi: "BLS CPI-U",
};

function cap(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

function StoryView({ story, label, famName }: { story: Story; label: string | null; famName: string }) {
  const { tellings, marks, fresh, freshList } = useMemo(() => build(story), [story]);
  const narrators = [...new Set(story.tellings.map((t) => t.narrator))];
  const last = story.tellings[story.tellings.length - 1];
  const guest = story.family === "guestbook";
  const noted = new Set(story.footnotes.map((f) => f.claim_id));
  const unnoted = story.claims.filter((c) => !noted.has(c.id) && c.status !== "skipped_private");
  const famTitle = familyTitle(story.family, famName);
  // a "same story?" question compared a telling with one candidate; keep only the ones about this story
  const decisions = story.decisions.filter((d) => {
    const t = retellTarget(d.kind);
    return t === null || t === story.id;
  });

  return (
    <>
      <header className="story-head">
        <p className="crumb">
          <Link href={`/family/${story.family}`}>{famTitle}</Link>
          {label && <span className="label-fict">{label}</span>}
        </p>
        <h1 className="h-app">{story.title}</h1>
        <p className="story-meta">
          {narrators.map((n) => (
            <span key={n} className="who">
              <span className="dot" style={{ background: tint(guest ? "guest" : n) }} />
              {n}
            </span>
          ))}
          <span>told {story.tellings.length === 1 ? "once" : `${story.tellings.length} times`}</span>
          {last?.call_date && <span>last told {callDay(last.call_date)}</span>}
          {marks.length > 0 && <span>{plural(marks.length, "footnote")}</span>}
        </p>
        {story.summary && <p className="intro">{story.summary}</p>}
      </header>

      <div className="story-grid">
        <article className="chapter" aria-label="The tellings, in the narrators' words">
          {tellings.map((t, ti) => {
            const here = marks.filter((m) => m.t === ti);
            const isNew = fresh.get(ti);
            const list = freshList.get(ti) ?? [];
            return (
              <section key={t.id} className={ti === 0 ? "telling first" : "telling"}>
                <div className="t-rail" aria-hidden="true">
                  <span className="t-dot" style={{ background: tint(guest ? "guest" : t.narrator) }} />
                </div>
                <div className="t-body">
                  <h2 className="t-head">
                    <span className="t-kind">{ti === 0 ? "First told" : "Told again"}</span>
                    <span>{t.narrator}</span>
                    {t.call_date && <span className="t-date">{callDay(t.call_date)}</span>}
                  </h2>
                  <p className="words">
                    {t.spans.map(([a, b], si) => {
                      const ms = here.filter((m) => m.end === b);
                      const text = t.text.slice(a, b);
                      return (
                        <Fragment key={si}>
                          {isNew?.has(si) ? <mark className="new">{text}</mark> : text}
                          {ms.map((m) => (
                            <sup key={m.n} className="fn-ref">
                              <a href={`#fn-${m.n}`} id={`ref-${m.n}`} aria-label={`Footnote ${m.n}`}>
                                {m.n}
                              </a>
                            </sup>
                          ))}
                        </Fragment>
                      );
                    })}
                  </p>
                  {ti > 0 && list.length > 0 && (
                    <div className="fresh">
                      <span className="fresh-h">New this time</span>
                      <ul>
                        {list.map((d) => (
                          <li key={d}>{d}</li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              </section>
            );
          })}

        </article>

        <aside className="fn-rail" aria-labelledby="fn-h">
          <h2 id="fn-h" className="h-rail">
            Footnotes
          </h2>
          {marks.length === 0 ? (
            <p className="muted">No footnotes yet. Ibid adds one only when a public record has something to say about a date, the weather, a price or a place.</p>
          ) : (
            <ol className="fns">
              {marks.map((m) => (
                <li key={m.n} id={`fn-${m.n}`} className={`fn ${m.f.verdict}`}>
                  <div className="fn-top">
                    <a className="fn-n mono" href={`#ref-${m.n}`} aria-label={`Back to the text of footnote ${m.n}`}>
                      {m.n}
                    </a>
                    <VerdictChip f={m.f} />
                  </div>
                  {m.f.verdict === "contradicts" ? (
                    <p className="fn-text">
                      The record says: {m.f.text} <span className="differ">{m.who || "The narrator"} remembers it differently.</span>
                    </p>
                  ) : (
                    <p className="fn-text">{m.f.text}</p>
                  )}
                  {m.ev && (
                    <p className="fn-src">
                      {m.ev.url ? (
                        <a className="tlink" href={m.ev.url} rel="noopener">
                          {m.ev.title || SOURCE[m.ev.source] || m.ev.source}
                        </a>
                      ) : (
                        <span>{m.ev.title || SOURCE[m.ev.source] || m.ev.source}</span>
                      )}
                      {m.ev.published && <span> · {/^\d{4}-\d{2}-\d{2}/.test(m.ev.published) ? fullDate(m.ev.published) : m.ev.published}</span>}
                    </p>
                  )}
                </li>
              ))}
            </ol>
          )}
          <p className="muted small">On the call Ibid never mentions any of this. The narrator's words stay as they said them.</p>
        </aside>

        <div className="after">
          {story.disagreements.length > 0 && (
            <section className="versions-block" aria-labelledby="tv-h">
              <h2 id="tv-h" className="h-sec">
                Two versions
              </h2>
              <p className="sec-note">When two people remember the same event differently, Ibid keeps both and corrects neither.</p>
              {story.disagreements.map((d) => {
                const a = teller(story, d.version_a);
                const b = teller(story, d.version_b);
                const named = a && b && a !== b;
                const other = d.story_b && d.story_b !== story.id ? d.story_b : d.story_a !== story.id ? d.story_a : null;
                return (
                  <div key={d.id} className="tv">
                    <p className="tv-field">{cap(d.field)}</p>
                    <div className="tv-pair">
                      <div>
                        <span className="tv-who">
                          {named && <span className="dot" style={{ background: tint(a) }} />}
                          {named ? `${a} remembers` : "One telling"}
                        </span>
                        <p>{d.version_a}</p>
                      </div>
                      <div>
                        <span className="tv-who">
                          {named && <span className="dot" style={{ background: tint(b) }} />}
                          {named ? `${b} remembers` : "Another telling"}
                        </span>
                        <p>{d.version_b}</p>
                      </div>
                    </div>
                    <p className="tv-foot">
                      Both kept
                      {d.p != null && (
                        <>
                          {" "}
                          · Jev <span className="mono">p {p2(d.p)}</span> that they genuinely differ
                        </>
                      )}
                      {other && (
                        <>
                          {" "}
                          · <Link className="tlink" href={`/story/${other}`}>the other telling</Link>
                        </>
                      )}
                    </p>
                  </div>
                );
              })}
            </section>
          )}

          {unnoted.length > 0 && (
            <section className="checked" aria-labelledby="chk-h">
              <h2 id="chk-h" className="h-sec">
                Looked up, no footnote
              </h2>
              <p className="sec-note">Claims Ibid tried to check. No footnote means it found nothing it could cite, so it says nothing.</p>
              <ul>
                {unnoted.map((c) => (
                  <li key={c.id}>
                    <span className="c-text">{c.text}</span>
                    <span className="c-st">
                      {c.kind && <span className="chip">{c.kind}</span>}
                      {STATUS[c.status ?? ""] ?? "Not checked."}
                    </span>
                  </li>
                ))}
              </ul>
            </section>
          )}

          {decisions.length > 0 && (
            <section className="ledger-block" aria-labelledby="led-h">
              <h2 id="led-h" className="h-sec">
                Decisions on this story
              </h2>
              <p className="sec-note">Every judgement Ibid made about these tellings, as Jev returned it. It acts on its own only above the thresholds.</p>
              <div className="table-scroll">
                <table className="ledger">
                  <thead>
                    <tr>
                      <th scope="col">Question</th>
                      <th scope="col" className="r">p</th>
                      <th scope="col" className="r">Confidence</th>
                      <th scope="col">Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {decisions.map((d) => (
                      <tr key={d.id}>
                        <td>{kindLabel(d.kind)}</td>
                        <td className="mono r">{p2(d.p)}</td>
                        <td className="mono r">{p2(d.confidence)}</td>
                        <td>
                          <ActionChip action={d.action} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </div>
      </div>
    </>
  );
}
