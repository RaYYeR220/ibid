import { useEffect, useState } from "react";
import "../styles/app.css";
import { api, ApiError, type Decision, type Family, type Review, type StoryRow } from "../api";
import { Nav } from "../components/Nav";
import { Footer } from "../components/Footer";
import { PMeter } from "../components/PMeter";
import { ActionChip } from "../components/Chips";
import { Link, useTitle } from "../router";
import { callDay, familyTitle, p2, plural } from "../lib/format";
import { tint } from "../lib/narrators";
import { kindLabel } from "../lib/decisions";
import { T } from "../lib/config";

type State =
  | { kind: "loading" }
  | { kind: "missing" }
  | { kind: "error" }
  | { kind: "ok"; fam: Family; stories: StoryRow[]; reviews: Review[]; decisions: Decision[] };

const INTRO: Record<string, string> = {
  hallorans:
    "Walt, June and Gene, as told to Ibid on weekly calls. Each story keeps every telling, the footnotes from the record, and both versions wherever they remember it differently.",
  guestbook:
    "Stories from people who talked to Ibid on its public line. Ibid never phones anyone from here, and never brings up one guest's story with another.",
};

export function FamilyPage({ slug }: { slug: string }) {
  const [s, setS] = useState<State>({ kind: "loading" });
  useTitle(s.kind === "ok" ? `${familyTitle(slug, s.fam.family.name)} · Ibid` : "Ibid");

  useEffect(() => {
    const ac = new AbortController();
    Promise.all([
      api.family(slug, ac.signal),
      api.stories(slug, ac.signal),
      api.reviews(slug, ac.signal).catch(() => [] as Review[]),
      api.decisions(slug, 14, ac.signal).catch(() => [] as Decision[]),
    ])
      .then(([fam, stories, reviews, decisions]) => setS({ kind: "ok", fam, stories, reviews, decisions }))
      .catch((e) => {
        if (ac.signal.aborted) return;
        setS({ kind: e instanceof ApiError && e.status === 404 ? "missing" : "error" });
      });
    return () => ac.abort();
  }, [slug]);

  return (
    <>
      <Nav />
      <main id="main" className="page">
        <div className="wrap">
          {s.kind === "loading" && <p className="loading">Opening the archive…</p>}
          {s.kind === "missing" && (
            <div className="empty">
              <p>There is no public family called “{slug}”.</p>
              <p>
                Try <Link className="tlink" href="/family/hallorans">the Hallorans</Link> or{" "}
                <Link className="tlink" href="/family/guestbook">the guestbook</Link>.
              </p>
            </div>
          )}
          {s.kind === "error" && (
            <div className="empty">
              <p>The archive did not answer. Reload the page in a moment.</p>
            </div>
          )}
          {s.kind === "ok" && <FamilyView slug={slug} {...s} />}
        </div>
      </main>
      <Footer />
    </>
  );
}

function FamilyView({ slug, fam, stories, reviews, decisions }: { slug: string; fam: Family; stories: StoryRow[]; reviews: Review[]; decisions: Decision[] }) {
  const title = familyTitle(slug, fam.family.name);
  const c = fam.counts;
  const guest = slug === "guestbook";
  const newest = [...stories].sort((a, b) => (b.last_told ?? "").localeCompare(a.last_told ?? "") || b.id - a.id);
  const rows = guest ? newest : stories;
  return (
    <>
      <header className="fam-head">
        {fam.family.label && <p className="label-fict">{fam.family.label}</p>}
        <h1 className="h-app">{title}</h1>
        {INTRO[slug] && <p className="intro">{INTRO[slug]}</p>}
        <dl className="counts">
          <div>
            <dt>Stories</dt>
            <dd className="num">{c.stories}</dd>
          </div>
          <div>
            <dt>Tellings</dt>
            <dd className="num">{c.tellings}</dd>
          </div>
          <div>
            <dt>Footnotes</dt>
            <dd className="num">{c.footnotes}</dd>
          </div>
          <div>
            <dt>Waiting on the family</dt>
            <dd className="num">{c.open_reviews}</dd>
          </div>
        </dl>
        {!guest && fam.narrators.length > 0 && (
          <ul className="narrators" aria-label="Narrators">
            {fam.narrators.map((n) => (
              <li key={n.id}>
                <span className="dot" style={{ background: tint(n.name) }} />
                <b>{n.name}</b>
                {n.relation && <span>{n.relation}</span>}
              </li>
            ))}
          </ul>
        )}
      </header>

      <div className="fam-grid">
        <section aria-labelledby="stories-h">
          <h2 id="stories-h" className="h-sec">
            Stories
          </h2>
          {rows.length === 0 ? (
            <div className="empty" style={{ marginTop: 18 }}>
              {guest ? (
                <>
                  <p>No guest stories yet. Talk to Ibid and yours will be the first one here.</p>
                  <Link className="btn pri sm" href="/talk">
                    <i />
                    Talk to Ibid
                  </Link>
                </>
              ) : (
                <p>No stories yet. They appear here after the first call is written up.</p>
              )}
            </div>
          ) : (
            <ol className="story-list">
              <li className="sl-head" aria-hidden="true">
                <span>Story</span>
                <span>Told by</span>
                <span className="r">Tellings</span>
                <span className="r">Footnotes</span>
                <span className="r">Last told</span>
              </li>
              {rows.map((r) => (
                <li key={r.id}>
                  <Link href={`/story/${r.id}`} className="sl-row">
                    <span className="sl-title">{r.title}</span>
                    <span className="sl-who">
                      {r.narrators.map((n) => (
                        <span key={n}>
                          <span className="dot" style={{ background: tint(guest ? "guest" : n) }} />
                          {n}
                        </span>
                      ))}
                    </span>
                    <span className={r.tellings > 1 ? "r num retold" : "r num"} aria-label={r.tellings > 1 ? `told ${r.tellings} times` : "told once"}>
                      {r.tellings}
                    </span>
                    <span className="r num" aria-label={plural(r.footnotes, "footnote")}>
                      {r.footnotes || "–"}
                    </span>
                    <span className="r sl-date">{callDay(r.last_told)}</span>
                  </Link>
                </li>
              ))}
            </ol>
          )}
        </section>

        <aside className="rail" aria-label="Decisions">
          <section aria-labelledby="rev-h" className="panel rail-sec">
            <h2 id="rev-h" className="h-rail">
              Waiting on the family
            </h2>
            {reviews.length === 0 ? (
              <p className="muted">Nothing to answer right now. When Ibid is unsure whether two tellings are the same story, the question lands here.</p>
            ) : (
              <ul className="reviews">
                {reviews.map((r) => (
                  <li key={r.id}>
                    <code className="md-line">- [ ] {r.prompt}</code>
                    <div className="rev-p">
                      <PMeter
                        p={r.p}
                        zone={[T.retellAsk, T.retellAuto]}
                        marks={[T.retellAsk, T.retellAuto]}
                        label={`Jev p ${p2(r.p)}, between ${T.retellAsk} and ${T.retellAuto}, so Ibid asks`}
                      />
                      <span className="mono">p {p2(r.p)}</span>
                    </div>
                  </li>
                ))}
              </ul>
            )}
            <p className="muted small">
              {guest ? "Whoever keeps the guestbook answers" : "The family answers"} by ticking the line in <span className="mono">review.md</span> in{" "}
              {guest ? "its" : "their"} Box folder. Ibid reads it on its next pass and merges the stories or keeps them apart. Visitors can read the
              question, not answer it.
            </p>
          </section>

          <section aria-labelledby="dec-h" className="panel rail-sec">
            <h2 id="dec-h" className="h-rail">
              Latest decisions
            </h2>
            {decisions.length === 0 ? (
              <p className="muted">No decisions yet.</p>
            ) : (
              <ul className="dec-list">
                {decisions.map((d) => (
                  <li key={d.id}>
                    <span className="dk">{kindLabel(d.kind)}</span>
                    <span className="mono dp">{d.p != null ? `p ${p2(d.p)}` : d.confidence != null ? `conf ${p2(d.confidence)}` : ""}</span>
                    <ActionChip action={d.action} />
                  </li>
                ))}
              </ul>
            )}
            <p className="muted small">Every decision is a probability from Jev, stored with what it was about.</p>
          </section>

          <section aria-labelledby="book-h" className="panel rail-sec">
            <h2 id="book-h" className="h-rail">
              The book
            </h2>
            {fam.book ? (
              <p className="muted">
                <a className="tlink" href={fam.book.url} rel="noopener">
                  {fam.book.name}
                </a>{" "}
                lives in the family's Box folder, typeset with real footnotes.
              </p>
            ) : (
              <p className="muted">Ibid typesets every chapter into Book.pdf in the family's Box folder. It appears here once it is published.</p>
            )}
          </section>
        </aside>
      </div>
    </>
  );
}
