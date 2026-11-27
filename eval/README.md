# Running the evals (on the Sprite)

From the repo root, pilot first. The cost figures are estimates from per-call rates in `eval/common.py`: note the
provider balances (Ollama, Jev, Pinecone, Apify) before the pilot and after it, correct `RATES` if they differ, and
only then start the full runs.

```
uv run python -m eval.retell.run --pilot        # -> results/scratch-pilot-retell.json
uv run python -m eval.footnotes.run --pilot     # -> results/scratch-pilot-footnotes.json
uv run python -m eval.retell.run                # -> results/retell.json
uv run python -m eval.footnotes.run             # -> results/footnotes.json
uv run python scripts/render_readme_numbers.py
```

- `--limit N` and `--pilot` write `results/scratch-*.json`, which the README never reads.
- One budget (`IBID_EVAL_MAX_USD`, default 2.00) is shared by both runners through `results/.eval-budget.json`
  (reset by a new `IBID_EVAL_RUN_ID`). A full run refuses to start when the pilot's estimate does not fit in what is left.
- A run that stops early (cap, crash) still writes its JSON with `partial: true` and `aborted`.
- Paid calls are never retried; a timeout is stored as a masked error.
- Every run start and finish is appended to `results/eval-runs.jsonl` (committed, never reset). A second full run of
  the same eval refuses to start unless `IBID_EVAL_RERUN_REASON` is set; the attempt number and the reason are printed
  in the README. A full run also needs a clean pilot from the same commit.
