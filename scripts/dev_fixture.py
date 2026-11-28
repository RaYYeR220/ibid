"""Development fixture for the web app: a local SQLite database with the two public families.

This is a DEV FIXTURE. It exists so the web app can be built and screenshotted on a laptop with no providers
connected. Production code never imports it, and nothing it writes is shipped.

    uv run python scripts/dev_fixture.py            # writes ./.data/dev-fixture/ibid.db (replaces its rows)
    IBID_DATA=./.data/dev-fixture uv run uvicorn ibid.server:app --port 8787

What is in it:
- The Hallorans, the fictional demo family (every person and line is invented), with stories, tellings, new
  details, claims, evidence, footnotes, two-versions rows, decisions, one open review, one held story, jobs and
  connector-log rows.
- The guestbook family, empty: guest stories only ever come from real calls.

The weather and price figures are real records (ERA5 reanalysis through the Open-Meteo archive, EIA, BLS
CPI-U). Probabilities other than 0.91 (merge), 0.62 (ask) and 0.78 (route) and every latency in the connector
log are placeholder values for layout work only.
"""

import argparse
import json
import sqlite3
from pathlib import Path

from ibid import db

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = ROOT / ".data" / "dev-fixture"
HALLORAN_LABEL = (
    "Fictional demo family — every person and line is invented; dates, weather and prices are real records"
)
GUESTBOOK_LABEL = "Stories from callers to the public demo line"
ERA5_1955 = (
    "https://archive-api.open-meteo.com/v1/archive?latitude=40.9868&longitude=-75.1946"
    "&start_date=1955-08-10&end_date=1955-08-24&daily=precipitation_sum&timezone=America/New_York"
)
ERA5_1971 = (
    "https://archive-api.open-meteo.com/v1/archive?latitude=40.9868&longitude=-75.1946"
    "&start_date=1971-11-25&end_date=1971-11-25&daily=precipitation_sum,snowfall_sum,temperature_2m_max,"
    "temperature_2m_min&timezone=America/New_York"
)
EIA_URL = "https://www.eia.gov/totalenergy/data/monthly/"
CPI_URL = "https://fred.stlouisfed.org/series/CPIAUCNS"
DIANE_URL = "https://en.wikipedia.org/wiki/Hurricane_Diane"

# Sundays of the demo calls (fictional), 16:00 UTC.
SUN = {d: f"2026-11-{d:02d}T16:00:00Z" for d in (1, 8, 15, 22)}


def insert(conn: sqlite3.Connection, table: str, **row: object) -> int:
    cols = ", ".join(row)
    marks = ", ".join("?" * len(row))
    cur = conn.execute(f"INSERT INTO {table}({cols}) VALUES({marks})", tuple(row.values()))
    return int(cur.lastrowid or 0)


def decision(
    conn: sqlite3.Connection,
    kind: str,
    subject: tuple[str, int],
    p: float | None,
    action: str,
    at: str,
    confidence: float | None = None,
) -> int:
    return insert(
        conn,
        "decisions",
        kind=kind,
        subject_type=subject[0],
        subject_id=subject[1],
        request_json="{}",
        response_json="{}",
        p=p,
        confidence=confidence,
        action=action,
        created_at=at.replace("T16:00:00Z", "T16:31:00.000Z"),
    )


def build(conn: sqlite3.Connection) -> dict[str, int]:
    hal = insert(conn, "families", slug="hallorans", name="Halloran", pinecone_ns="hallorans", public=1,
                 label=HALLORAN_LABEL)
    insert(conn, "families", slug="guestbook", name="Guestbook", pinecone_ns="guestbook", public=1,
           label=GUESTBOOK_LABEL)
    walt = insert(conn, "narrators", family_id=hal, name="Walt", relation="grandfather", tz="America/New_York")
    june = insert(conn, "narrators", family_id=hal, name="June", relation="grandmother", tz="America/New_York")
    gene = insert(conn, "narrators", family_id=hal, name="Gene", relation="Walt's brother", tz="America/New_York")

    def call(narrator: int, day: int) -> int:
        return insert(conn, "calls", narrator_id=narrator, el_conversation_id=f"fixture-{narrator}-{day}",
                      direction="outbound", status="done", started_at=SUN[day], ended_at=SUN[day].replace("16:00", "16:24"))

    c_w1, c_w8, c_j8, c_w15, c_g15, c_w22, c_j22 = (
        call(walt, 1), call(walt, 8), call(june, 8), call(walt, 15), call(gene, 15), call(walt, 22), call(june, 22)
    )
    c_j15 = call(june, 15)  # the held telling's call: everything about it stays out of public view

    def story(title: str, summary: str, call_id: int, status: str = "active") -> int:
        return insert(conn, "stories", family_id=hal, title=title, summary=summary, status=status,
                      created_call_id=call_id)

    def telling(story_id: int, call_id: int, narrator: int, text: str) -> int:
        return insert(conn, "tellings", story_id=story_id, call_id=call_id, narrator_id=narrator, text=text)

    def claim(story_id: int, telling_id: int, text: str, kind: str, route_p: float | None, status: str) -> int:
        return insert(conn, "claims", story_id=story_id, telling_id=telling_id, text=text, kind=kind,
                      route=kind, route_p=route_p, status=status)

    def evidence(claim_id: int, source: str, title: str, url: str, published: str | None, excerpt: str) -> int:
        return insert(conn, "evidence", claim_id=claim_id, source=source, title=title, url=url,
                      published=published, excerpt=excerpt, raw_json="{}")

    def footnote(claim_id: int, evidence_id: int, verdict: str, p: float, text: str) -> int:
        return insert(conn, "footnotes", claim_id=claim_id, evidence_id=evidence_id, verdict=verdict, p=p, text=text)

    # Story ids follow first telling, as the pipeline would make them.
    gas = story("First licence, gas at 29¢", "Walt's driver's licence in 1960 and the price of gas.", c_w1)
    t_gas = telling(gas, c_w1, walt, "Gas was twenty-nine cents a gallon the year I got my license. That was 1960, "
                    "and I thought I was a big shot driving my father's Ford down Main Street.")
    catfish = story("The Delaware catfish", "Summer 1962, a catfish out of the Delaware.", c_w1)
    t_cat1 = telling(catfish, c_w1, walt, "Summer of sixty-two I pulled a catfish out of the Delaware, forty pounds "
                     "if it was an ounce. Took two of us to get it up the bank.")
    t_cat2 = telling(catfish, c_w15, walt, "Did I tell you about the catfish? Summer of sixty-two, out of the "
                     "Delaware. Forty pounds if it was an ounce. We carried it home in a washtub.")
    flood = story("The '55 flood", "August 1955 on Main Street in Stroudsburg, the night the creek came up.", c_w8)
    t_fl1 = telling(flood, c_w8, walt, "So the water came up in August of fifty-five, the night the creek went crazy. "
                    "We lived on Main Street in Stroudsburg then. I remember it coming in around two in the morning, "
                    "a roar like a train. We went up the hill to the Millers' house. Granddad came along in his socks. "
                    "The store front and the plate window were gone by morning.")
    met = story("How we met", "Walt and June, 1965: where they first met.", c_w8)
    t_met_w = telling(met, c_w8, walt, "I met June at the Grange dance in Sciota, September of sixty-five. "
                      "Yellow dress. I asked her twice.")
    t_met_j = telling(met, c_j8, june, "We met at the church picnic, July of sixty-five. He spilled lemonade on my "
                      "shoes. He'll tell you it was a dance. There was no dance until September, and by then we were "
                      "going steady.")
    dress = story("The yellow dress", "June's yellow dress from the Sears in Stroudsburg, 1965.", c_j8)
    t_dress = telling(dress, c_j8, june, "I paid four dollars for that yellow dress at the Sears in Stroudsburg. "
                      "Wore it until the seams gave out.")
    t_fl_g = telling(flood, c_g15, gene, "He'll tell you it was the middle of the night but honestly it was closer to "
                     "three. We went up the Dixie Avenue hill, not to the Millers'. Granddad was in his bare feet. "
                     "The store front and the plate window were gone.")
    thanks = story("Thanksgiving '71", "Thanksgiving 1971 at June's mother's house.", c_w15)
    t_th_w = telling(thanks, c_w15, walt, "Thanksgiving of seventy-one we got snowed in at June's mother's. "
                     "Couldn't get the car up the hill.")
    t_th_j = telling(thanks, c_j22, june, "Thanksgiving seventy-one it rained so hard the power went out before the "
                     "turkey was in. We ate by the oil lamp at my mother's.")
    t_fl2 = telling(flood, c_w22, walt, "Did I ever tell you about the flood? Mom tied a dish towel around my wrist "
                    "so she wouldn't lose me going up the hill to the Millers'. It had rained the whole week before, "
                    "too. The ground couldn't take any more. Next morning the cash register had floated clear across "
                    "the floor, and the Army handed out water in milk cartons.")
    bus = story("No school bus for a month", "After the flood, Walt's father drove the boys to school.", c_w22)
    t_bus = telling(bus, c_w22, walt, "No school bus for a month after. My father drove us in the Ford.")
    pies = story("Wednesday pies", "June's Thanksgiving pies, always baked the day before.", c_j22)
    telling(pies, c_j22, june, "I always made the pies on the Wednesday. Mincemeat and pumpkin, and Walt would "
            "sneak a slice of the pumpkin before anyone sat down.")
    held = story("Held for review", "Placeholder for a telling the privacy check held back.", c_j15, status="private")
    telling(held, c_j15, june, "(dev fixture placeholder: this telling is held back until the family reviews it)")

    # Told again: details new in a later telling.
    for text, tid, cid in (
        ("Mom tied a dish towel around Walt's wrist going up the hill", t_fl2, c_w22),
        ("It had rained the whole week before", t_fl2, c_w22),
        ("The cash register floated across the floor", t_fl2, c_w22),
        ("The Army handed out water in milk cartons", t_fl2, c_w22),
        ("They carried the catfish home in a washtub", t_cat2, c_w15),
    ):
        story_id = flood if tid == t_fl2 else catfish
        insert(conn, "details", story_id=story_id, telling_id=tid, text=text, first_seen_call_id=cid, source="agent")

    # Two versions (version_a = the earlier telling, version_b = the newer one, as ingest writes them).
    for field, a, b, p, ta, tb, sid in (
        ("what time the water came", "around two in the morning", "closer to three", 0.84, t_fl1, t_fl_g, flood),
        ("which hill they climbed", "up the hill to the Millers'", "up the Dixie Avenue hill", 0.86, t_fl1, t_fl_g, flood),
        ("what Granddad had on his feet", "his socks", "bare feet", 0.81, t_fl1, t_fl_g, flood),
        ("where they first met", "the Grange dance in Sciota, September 1965",
         "the church picnic, July 1965", 0.88, t_met_w, t_met_j, met),
        ("the weather that Thanksgiving", "snowed in, couldn't get the car up the hill",
         "rain so hard the power went out", 0.83, t_th_w, t_th_j, thanks),
    ):
        insert(conn, "disagreements", story_a=sid, story_b=None, field=field, version_a=a, version_b=b, p=p,
               telling_a=ta, telling_b=tb)

    # Claims, evidence, footnotes (REAL figures; verdict p values are placeholders).
    k = claim(flood, t_fl1, "The water came up in August 1955, the night the creek went crazy, in Stroudsburg.",
              "weather", 0.86, "done")
    e = evidence(k, "era5", "ERA5 reanalysis (Open-Meteo archive)", ERA5_1955, "1955-08-18",
                 "18 Aug 1955: 80.1 mm precipitation; 13 Aug 1955: 104.1 mm.")
    footnote(k, e, "supports", 0.93, "ERA5 puts 80.1 mm of rain on Stroudsburg on 18 Aug 1955, the day of Hurricane "
             "Diane, five days after 104.1 mm from Connie.")
    e = evidence(k, "web", "Hurricane Diane", DIANE_URL, None,
                 "The swollen Brodhead Creek virtually submerged a summer camp, killing 37 people.")
    footnote(k, e, "context", 0.74, "The swollen Brodhead Creek virtually submerged a summer camp, killing 37 people.")
    k_week = claim(flood, t_fl2, "It had rained the whole week before the flood.", "weather", 0.81, "done")
    e = evidence(k_week, "era5", "ERA5 reanalysis (Open-Meteo archive)", ERA5_1955, "1955-08-13",
                 "13 Aug 1955: 104.1 mm precipitation (peak hour 10:00, 13.4 mm).")
    footnote(k_week, e, "supports", 0.9, "ERA5 has 104.1 mm on 13 Aug 1955, Hurricane Connie's rain: Diane's 80 mm "
             "fell on ground Connie had soaked five days earlier.")
    k_th = claim(thanks, t_th_w, "Thanksgiving 1971 they were snowed in at June's mother's house.", "weather",
                 0.78, "done")
    e = evidence(k_th, "era5", "ERA5 reanalysis (Open-Meteo archive)", ERA5_1971, "1971-11-25",
                 "25 Nov 1971: 47.2 mm precipitation, 0.0 cm snowfall, 0.1 to 2.2 °C.")
    footnote(k_th, e, "context", 0.77, "On 25 Nov 1971 ERA5 has 47.2 mm falling at 1–2 °C over Stroudsburg: rain in "
             "town, though there may have been snow up the hill. Walt remembers snow; June remembers rain.")
    k_th_j = claim(thanks, t_th_j, "Thanksgiving 1971 it rained so hard the power went out.", "weather", 0.83, "done")
    e = evidence(k_th_j, "era5", "ERA5 reanalysis (Open-Meteo archive)", ERA5_1971, "1971-11-25",
                 "25 Nov 1971: rain every hour 00:00 to 13:00, 1.1 to 5.5 mm/h; 47.2 mm in the day.")
    footnote(k_th_j, e, "supports", 0.88, "ERA5 has rain over Stroudsburg every hour from midnight to 1 p.m. on "
             "25 Nov 1971, 47.2 mm in the day.")
    k_gas = claim(gas, t_gas, "Gas was 29 cents a gallon in 1960.", "price", 0.92, "done")
    e = evidence(k_gas, "web", "EIA Monthly Energy Review, Table 9.4", EIA_URL, "1960",
                 "U.S. city average, leaded regular gasoline, 1960: 31.1 cents per gallon.")
    footnote(k_gas, e, "supports", 0.86, "U.S. average for regular gas in 1960: 31.1¢ (EIA), about $3.30 in 2024 "
             "dollars (BLS CPI-U).")
    k_dress = claim(dress, t_dress, "The yellow dress cost four dollars at Sears in 1965.", "price", 0.9, "done")
    e = evidence(k_dress, "bls_cpi", "CPI-U annual average (BLS)", CPI_URL, "1965", "CPI-U 1965: 31.5; 2024: 313.689.")
    footnote(k_dress, e, "context", 0.8, "$4 in 1965 is about $40 in 2024 dollars (BLS CPI-U).")
    k_cat = claim(catfish, t_cat1, "A forty-pound catfish from the Delaware in summer 1962.", "newspaper", 0.71,
                  "skipped")
    k_power = claim(thanks, t_th_j, "The power went out on Thanksgiving 1971.", "web", 0.66, "skipped")

    # Jev decisions. 0.91, 0.62 and the 0.78 route are from the demo script; the rest are placeholders.
    decision(conn, f"retell_s{flood}", ("call", c_w22), 0.91, "auto", SUN[22])
    ask = decision(conn, f"retell_s{flood}", ("call", c_w22), 0.62, "ask", SUN[22])
    decision(conn, f"retell_s{catfish}", ("call", c_w15), 0.89, "auto", SUN[15])
    decision(conn, f"retell_s{flood}", ("call", c_g15), 0.87, "auto", SUN[15])
    decision(conn, f"retell_s{met}", ("call", c_j8), 0.86, "auto", SUN[8])
    decision(conn, f"retell_s{thanks}", ("call", c_j22), 0.88, "auto", SUN[22])
    decision(conn, f"retell_s{thanks}", ("call", c_j22), 0.31, "skip", SUN[22])
    for i, p in enumerate((0.84, 0.86, 0.81)):
        decision(conn, f"two_versions_{i}", ("call", c_g15), p, "auto", SUN[15])
    decision(conn, "two_versions_0", ("call", c_j8), 0.88, "auto", SUN[8])
    decision(conn, "two_versions_0", ("call", c_j22), 0.83, "auto", SUN[22])
    for claim_id, conf, at in ((k, 0.86, SUN[8]), (k_week, 0.81, SUN[22]), (k_th, 0.78, SUN[15]),
                               (k_th_j, 0.83, SUN[22]), (k_gas, 0.92, SUN[1]), (k_dress, 0.9, SUN[8]),
                               (k_cat, 0.71, SUN[1]), (k_power, 0.66, SUN[22])):
        decision(conn, "route", ("claim", claim_id), None, "auto" if claim_id not in (k_cat, k_power) else "skip",
                 at, confidence=conf)
    for claim_id, p, at in ((k, 0.93, SUN[8]), (k_week, 0.9, SUN[22]), (k_th, 0.77, SUN[15]),
                            (k_th_j, 0.88, SUN[22]), (k_gas, 0.86, SUN[1]), (k_dress, 0.8, SUN[8])):
        decision(conn, "verdict_e0", ("claim", claim_id), p, "auto", at)
    decision(conn, "privacy", ("story", held), 0.82, "hold", SUN[15])
    for nid, at, p in ((walt, SUN[22], 0.74), (june, SUN[22], 0.68), (gene, SUN[15], 0.71)):
        decision(conn, "next_question", ("narrator", nid), p, "auto", at, confidence=p)
        decision(conn, "wrap_up", ("narrator", nid), 0.12, "skip", at)

    insert(conn, "reviews", decision_id=ask, prompt="Is this the same story as \"The '55 flood\"? (p=0.62)",
           box_line_key=f"review-{ask}", status="open", telling_id=t_bus, candidate_story_id=flood)
    insert(conn, "reviews", decision_id=None, prompt="Hold this telling out of the book? (privacy)",
           box_line_key=f"privacy-{held}", status="open", telling_id=None, candidate_story_id=held)
    insert(conn, "questions", narrator_id=walt, text="Ask about the first car he owned", source="family")

    # Jobs and the agent's computer.
    for kind, status in (("ingest", "done"), ("ingest", "done"), ("research", "done"), ("research", "done"),
                         ("chapter", "done"), ("chapter", "queued"), ("book", "queued")):
        insert(conn, "jobs", kind=kind, payload_json="{}", status=status, attempts=1 if status == "done" else 0)
    providers = ("apify", "box", "elevenlabs", "flymachines", "ollama", "pinecone", "typesafe")
    db.kv_set(conn, "gateway.connection_ids", json.dumps({p: f"fixture-{p}" for p in providers}))
    db.kv_set(conn, "wake.last_unix", "1795363200")  # Sun 22 Nov 2026 16:00 UTC

    # Connector log (format of real rows; latencies are placeholders).
    for i, (provider, method, path, status, ms, fam) in enumerate((
        ("elevenlabs", "GET", "/v1/convai/conversations/fixture-conv-1", 200, 233, hal),
        ("ollama", "POST", "/v1/chat/completions", 200, 1840, hal),
        ("pinecone", "POST", "/indexes/ibid-stories/records/namespaces/hallorans/search", 200, 38, hal),
        ("typesafe", "POST", "/v1/systemone", 200, 612, hal),
        ("ollama", "POST", "/v1/chat/completions", 200, 2210, hal),
        ("typesafe", "POST", "/v1/systemone", 200, 540, hal),
        ("apify", "POST", "/v2/acts/apify~rag-web-browser/runs", 201, 302, hal),
        ("apify", "GET", "/v2/actor-runs/Xk2fH8sLq0P1mN7aZ", 200, 95, hal),
        ("typesafe", "POST", "/v1/systemone", 200, 577, hal),
        ("pinecone", "POST", "/indexes/ibid-stories/records/namespaces/hallorans/upsert", 200, 71, hal),
        ("ollama", "POST", "/v1/chat/completions", 200, 3120, hal),
        ("box", "POST", "/upload/files/content", 201, 410, hal),
        ("flymachines", "GET", "/v1/apps/ibid-clock/machines", 200, 120, None),
        ("ollama", "POST", "/v1/chat/completions", 200, 412, hal),
    )):
        insert(conn, "gateway_log", provider=provider, method=method, path=path, status=status, ms=ms,
               family_id=fam, created_at=f"2026-11-22T16:{32 + i:02d}:05.000Z")
    return {"hallorans": hal}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the web app's local dev fixture database.")
    parser.add_argument("--data", type=Path, default=DEFAULT_DIR, help="data directory (default ./.data/dev-fixture)")
    args = parser.parse_args(argv)
    path = args.data / "ibid.db"
    conn = db.connect(path)
    try:
        db.migrate(conn)
        # start from empty tables (works while a dev server has the file open)
        conn.execute("PRAGMA foreign_keys=OFF")
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        with db.transaction(conn):
            for table in tables:
                conn.execute(f"DELETE FROM {table}")
        conn.execute("PRAGMA foreign_keys=ON")
        with db.transaction(conn):
            build(conn)
    finally:
        conn.close()
    print(f"dev fixture written to {path}")
    print(f"run: IBID_DATA={args.data} uv run uvicorn ibid.server:app --port 8787")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
