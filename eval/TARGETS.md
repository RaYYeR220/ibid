# Pre-registered targets

Written before the first run of either eval. The targets below are fixed; they are not adjusted after seeing results.
The README numbers are rendered from `results/*.json` by `scripts/render_readme_numbers.py`, which also states
whether each target was met.

## Retelling (`eval/retell/dataset.jsonl`, 78 pairs: 36 same event, 42 different)

Headline metric: **false-merge rate** = share of different-event pairs that a method treats as the same story.
For Ibid that means merged automatically (Jev p >= `retell_auto`, 0.85); pairs that land in the ask band
(0.50 <= p < 0.85) go to the family for review and are not merges.

- **T1.** Ibid false-merge rate ≤ 5.0%.
- **T2.** Ibid false-merge rate ≤ half of the cosine baseline's false-merge rate. The baseline is the Pinecone
  `llama-text-embed-v2` cosine score with its threshold tuned on the even-numbered ids and evaluated on the
  odd-numbered ids, and the reverse. The comparison uses the pooled out-of-sample false-merge rate (every pair is
  predicted with the threshold tuned on the other half).

T2 is computed on the pairs both the cosine baseline and Ibid scored; T3's baseline clause on the claims both the
LLM-memory baseline and Ibid scored. A target is judged only for a complete run (not partial, not a pilot, no
`--limit`, every item scored by every method); otherwise it is reported as not evaluable.

Both T1 and T2 must hold for the retell target to count as met.

Secondary metrics, reported without targets: Ibid auto-merge recall, Ibid ask rate (overall, on same-event pairs,
on different-event pairs), Brier score of Jev p, recall on the cross-narrator same-event pairs, and for the cosine
and single-LLM-judge baselines: false-merge rate, recall, accuracy.

## Footnotes (`eval/footnotes/dataset.jsonl`, 52 claims with ground truth)

Headline metric: **false-"contradicts" count** = number of claims for which the method says "contradicts" while the
ground truth is not "contradicts" (reported as a rate too).

- **T3.** Ibid false-contradicts ≤ 2 of 52 AND strictly below the LLM-memory baseline.

Secondary metrics, reported without targets: supported-claim recall (ground truth "supports" predicted "supports"),
abstain rate (predicted "unverifiable"; for Ibid this includes "context" footnotes and claims that were not routed
to a source), contradicts recall, confusion matrix, per-kind breakdown, the same numbers for the Ollama-from-memory
baseline. A claim whose lookup fails (source error) is counted as an error, never as a verdict, and is listed in the
results; the rates are computed over the scored claims.

## Cost

One full run of both evals is capped by `IBID_EVAL_MAX_USD` (default 2.00) against a running estimate; a run that
hits the cap stops and writes partial results flagged `partial: true`.

Secondary, no target: cosine's false-merge rate at the threshold that reaches Ibid's auto-merge recall (matched
recall).
