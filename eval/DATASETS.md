# Ibid eval datasets

These are the two labelled sets behind the numbers in the README. They live next to the runners: `eval/retell/dataset.jsonl` (retold-story pairs, the narrator "Wendell" is fictional) and `eval/footnotes/dataset.jsonl` (claims with known ground truth). The narrators and their tellings are fictional; the background events, weather values and prices are real and each row carries its source.


## eval/retell/dataset.jsonl (78 rows)
- same_event=true: 36 (30 `same_narrator`, 6 `cross_narrator` with a conflicting fact told by a different narrator: sibling, spouse, daughter-in-law style)
- same_event=false: 42 = 36 `hard_neg:<theme>` + 6 `easy_neg`
- Structure: 18 "families", each two distinct events sharing narrator, place, people, vocabulary (two floods, two fishing trips with the same uncle, first/second car, two Thanksgivings, two dances, two blizzards, two weddings, two hurricanes, two Polish Christmas Eves/political events, two Irish storms...). Each event has an earlier telling `a` (108-124 words, spoken style) and a later telling `b`. Positives pair a/b of the same event; hard negatives pair `a` of one event with `b` of the sibling event (both directions); easy negatives pair unrelated families.
- 10 narrators: Wendell (PA), June (MS Gulf Coast), Earl (IA), Dolores (Chicago), Bud (TX), Marguerite (LA), Hank (OR), Ruth (MN), Stanislawa (Poland), Seamus (Ireland). Secondary narrators in cross-narrator rows: Gene, Lila, Pauline, Frank, Odile, Beth.
- Number/wording drift is deliberate (e.g. forty pounds -> near fifty; blister half dollar -> silver dollar; power out 9 vs 11 days). `new_details_in_b` lists details absent from `a`. Cross-narrator rows list the conflicts in `notes`.
- Texts are synthetic (written for this eval, not real oral histories). Real background events: Hurricane Diane 1955, Agnes 1972, Camille 1969, Frederic 1979, Armistice Day blizzard 1940, Mississippi flood Apr 1965, Columbus Day storm 1962, Dec 1964 Oregon flood, Chicago blizzards 1967/1979, Gdansk Aug 1980, martial law 13 Dec 1981, Dec 1970 shipyard shootings, Debbie 1961, Charley 1986. Narrator-level details (e.g. death counts, who was where) are fiction and not verified.

## eval/footnotes/dataset.jsonl (52 rows)
| kind | rows | supports | contradicts | unverifiable |
|---|---|---|---|---|
| weather | 16 | 8 | 6 | 2 |
| price | 10 | 6 | 3 | 1 |
| newspaper | 7 | 4 | 3 | 0 |
| web | 9 | 6 | 3 | 0 |
| place | 6 | 4 | 1 | 1 |
| none | 4 | 0 | 0 | 4 |
| total | 52 | 28 | 16 | 8 |

## How ground truth was obtained
- weather: Open-Meteo ERA5 archive API, one request per event (coordinates hard-coded from well-known city centres rather than geocoded, to save requests), daily precipitation_sum, snowfall_sum, temperature_2m_max/min, wind_gusts_10m_max. Exact URL and exact returned values stored in `evidence`. `contradicts` only when the gap is large and unambiguous (e.g. 0.0 mm vs "snowing hard", 2.9 cm vs "three feet"). Two rows are `unverifiable` on purpose because ERA5 is known to understate known extremes (Chicago 13 Jul 1995 max 36.6 C; Chicago 26 Jan 1967 snowfall_sum 21.35 cm vs the well-documented ~23 in). A label of `contradicts` from ERA5 alone would be wrong there; good test of verifier restraint.
- price: FRED CSV of BLS Average Price Data (gas unleaded regular APU000074714, white bread APU0000702111, milk APU0000709112, eggs APU0000708111); EIA Monthly Energy Review Table 9.4 CSV for 1960/1965 leaded regular (annual average, MSN RLUCUUS, periods 196013 / 196513); minimum wage 1950 from the Wikipedia article. National averages: a narrator's local price can legitimately differ, noted per row.
- newspaper/web/place: Wikipedia article text fetched via the MediaWiki API (prop=extracts, plain text) and quoted in `evidence.value`. No actual newspaper archive page was opened; kind `newspaper` means "a dated event of the kind a newspaper would carry" and Wikipedia is the proxy source.
- none: private feelings and opinions, nothing checkable.
- Day-of-week claims (20 Jul 1969, 18 May 1980, 5 Feb 1978 = Sunday) computed locally with Python `datetime`, not fetched.

## Not verified / caveats
- The `newspaper` kind includes events after 1964 (the router only offers the newspaper source before 1964), and Wikipedia stands in for a newspaper archive.
- The footnotes eval scores extracted claims, not full tellings; the `telling` field is context only and is never given to a method.
- No movie ticket price row (no source opened). No Polish or Irish weather beyond Dublin 16 Sep 1961.
- The Lions 1962 game weather: ERA5 is a daily 0.0 mm for Detroit on 1962-11-22; the contradiction is against that value only.
- Rows in `eval/footnotes/dataset.jsonl` with kind `newspaper` have Wikipedia as source, not a newspaper.
- Seamus's "eleven died" is narrator fiction; actual Irish toll of the Sept 1961 storm was not checked.

## URLs fetched (about 43 HTTP requests, one 429 from Wikipedia on the first burst, then slowed down)
Open-Meteo ERA5 archive (13), pattern `https://archive-api.open-meteo.com/v1/archive?latitude=<lat>&longitude=<lon>&start_date=<s>&end_date=<e>&daily=precipitation_sum,snowfall_sum,temperature_2m_max,temperature_2m_min,wind_gusts_10m_max&timezone=auto`; exact URLs are in each weather row's `evidence.url`:
- 41.0,-75.19 1955-08-17..19 (Stroudsburg)
- 42.36,-71.06 1978-02-05..08 (Boston)
- 40.44,-79.99 1950-11-23..26 (Pittsburgh)
- 41.85,-87.65 1995-07-12..14 and 1967-01-25..27 (Chicago)
- 41.59,-93.62 1963-11-28 (Des Moines)
- 30.37,-89.09 1969-08-17..18 (Gulfport)
- 44.98,-93.27 1982-01-16..18 (Minneapolis)
- 53.35,-6.26 1961-09-16 (Dublin)
- 42.33,-83.05 1962-11-22 (Detroit)
- 42.89,-78.88 1977-01-28..29 (Buffalo)
- 38.63,-90.2 1980-07-14..16 (St. Louis)
- 27.95,-82.46 1983-12-25 (Tampa)

Wikipedia via `https://en.wikipedia.org/w/api.php?action=query&prop=extracts&explaintext=1&redirects=1&format=json&titles=<title>` for: Apollo 11; 1976 United States presidential election; Space Shuttle Challenger disaster; Hurricane Diane; Blizzard of 1977; Great Blizzard of 1978; Super Bowl III; Walmart; Ebbets Field; Super Bowl XX; 1969 World Series; Marshall Field and Company; Boston Garden (twice); 1962 Detroit Lions season; 1980 eruption of Mount St. Helens; Minimum wage in the United States; Northeastern United States blizzard of 1978; Woolworth's; Hudson's. (Also attempted and returned empty: List of Detroit Lions Thanksgiving Day games, Hudson's (department store), J. L. Hudson Company, Thanksgiving Day football games Detroit Lions, Woolworth Building.) Human-readable page URLs are in each row's `evidence.url`.

FRED: `https://fred.stlouisfed.org/graph/fredgraph.csv?id=` APU000074714, APU0000702111, APU0000709112, APU0000708111.
EIA: `https://www.eia.gov/totalenergy/data/browser/csv.php?tbl=T09.04`.
