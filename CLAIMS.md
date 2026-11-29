# Claims

Every public statement in [README.md](README.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), tagged by the
evidence behind it.

| Tier | Meaning |
|---|---|
| **REPRODUCIBLE** | Anyone can check it from this repository without accounts: a test (`uv run pytest -q <file>::<test>`), a script, a line of code, or a public URL. |
| **VERIFIED-LIVE** | Checked on the live deployment, https://ibid-b64qv.sprites.app, with the date and the evidence (a public URL, the live smoke test `scripts/smoke.py --write` on the Sprite, or a measurement). A row still marked **(pending)** says why. |
| **MODELED** | An estimate, a design intent, or fictional demo content. Not a measurement. |
| **NOT-CLAIMED** | Something Ibid does not do or does not say. Listed at the end. |

Test paths below are under `tests/`. At the current commit the whole suite gives `863 passed, 4 skipped`
(`uv run pytest -q`; the four skipped tests need POSIX file modes or bash).

## Fly.io Sprite, connectors and the job queue

| Claim | Tier | Evidence |
|---|---|---|
| No provider key is stored on the Sprite; every provider call goes through the Sprites gateway and the client never sends an `Authorization` header | REPRODUCIBLE | `test_gateway.py::test_no_authorization_header_sent`, `test_url_includes_connection_id`; `deploy/README.md` stores nothing secret; `src/ibid/config.py` `Secrets` holds only Ibid's own four random secrets |
| Every connector answers through the gateway from the Sprite | VERIFIED-LIVE (29 Nov 2026) | `scripts/smoke.py --write` on the Sprite (deploy/README.md §4): gateway list, Ollama Cloud (`glm-5.3-flash`), TypeSafe Jev, Pinecone (upsert + search), Box (upload, download, new version), Apify (`apify/rag-web-browser`), ElevenLabs (agents), the Fly Machines custom API and Open-Meteo all `ok`. The connector does not forward Pinecone deletes, so the smoke record's cleanup is skipped; Ibid itself never deletes a vector |
| Every connector call is logged (provider, method, path without query string, status, ms, family) | REPRODUCIBLE | `test_gateway.py::test_every_call_logged`, `test_path_query_string_stripped_in_log`, `test_gateway_rows_stamped_with_current_family` |
| Connection ids are discovered from the gateway list and cached; explicit ids win | REPRODUCIBLE | `test_gateway.py::test_discover_parses_list`, `test_explicit_ids_win_over_discovered`, `test_new_client_loads_stored_ids` |
| Checkpoints `before:ingest:<call>`, `after-call:<call>`, `before:merge:<review>` | REPRODUCIBLE | `test_ingest.py::test_ingest_end_to_end_with_fakes`, `test_boxsync.py::test_review_yes_merges_story`, `test_sprite.py::test_checkpoint_parses_last_ndjson_line` |
| Checkpoints appear on the live Sprite | VERIFIED-LIVE (29 Nov 2026) | [`/api/computer`](https://ibid-b64qv.sprites.app/api/computer) counted 31 checkpoints: `before:ingest:N` and `after-call:N` for every ingested call, plus `before:merge:<review>` for each merge the family confirmed (names visible with the admin bearer) |
| Ibid never restores a checkpoint itself | REPRODUCIBLE | code: `src/ibid/sprite.py` has only `checkpoint` and `list_checkpoints` |
| An hourly scheduled Machine posts to `/hooks/wake`; the wake only queues work | REPRODUCIBLE | `test_flymachines.py::test_waker_machine_config`, `test_waker_idempotent`; `test_routes.py::test_wake_never_runs_jobs_inline`, `test_wake_requires_secret` |
| The waker exists and fires | VERIFIED-LIVE (29 Nov 2026) | Fly app `ibid-prod-waker` with an hourly scheduled Machine posting to `/hooks/wake`, created through the Fly Machines custom API connector; `last_wake_unix` in [`/api/computer`](https://ibid-b64qv.sprites.app/api/computer) |
| The worker keeps the Sprite awake while jobs are pending (task expires after 300 s, renewed every 60 s) and lets it sleep when idle | REPRODUCIBLE | `test_sprite.py::test_keepawake_creates_renews_deletes`; `test_jobs.py::test_run_releases_keep_awake_when_idle`, `test_a_retry_backing_off_keeps_the_sprite_awake` |
| Jobs retry up to 3 attempts; jobs left running by a dead worker are requeued; a locked database never stops the loop | REPRODUCIBLE | `test_jobs.py::test_retry_then_dead_after_3`, `test_requeue_running_after_crash`, `test_run_survives_locked_queue` |
| Conversations are polled every 30 s while a call was active in the last 15 minutes | REPRODUCIBLE | `test_jobs.py::test_poll_scheduled_at_start_and_while_brain_active` |

## Calls and identity

| Claim | Tier | Evidence |
|---|---|---|
| Weekly calls on the family's day and hour in the narrator's time zone, never within six days, never paused narrators, never anyone in the guestbook | REPRODUCIBLE | `test_schedule.py::test_due_respects_timezone`, `test_not_due_within_6_days`, `test_due_skips_paused_narrators`; `test_guestbook.py::test_guestbook_narrators_never_scheduled` |
| An outbound call never rings twice; a definite refusal retries, an uncertain failure does not | REPRODUCIBLE | `test_calls.py::test_timeout_after_send_does_not_redial`, `test_worker_death_after_post_does_not_redial`, `test_4xx_rejection_clears_dialing_marker` |
| Outbound and inbound phone calls connect | VERIFIED-LIVE (pending) | not live: this deployment has no phone number (the Twilio account is a trial without a verified caller ID). Built and tested with mocks (`test_calls.py`, `test_routes.py`); the live check would be deploy/README.md §5 step 5 |
| Every opening says the call is recorded; guests are told it may appear on a public page and in a public book | REPRODUCIBLE | `test_agentcfg.py::test_every_opening_says_the_call_is_recorded`; text in `src/ibid/voice/agentcfg.py` |
| Narrator tokens are HMAC-signed, live 2 hours and are checked again against the call's start | REPRODUCIBLE | `test_calltoken.py::test_calltoken_rejects_tampered_and_expired`; `test_calls.py::test_narrator_token_ttl_2h`; `test_ingest.py::test_ingest_parks_expired_token_at_call_time` |
| Text a caller sends that names a narrator is ignored; only a signed token counts | REPRODUCIBLE | `test_brain.py::test_forged_narrator_id_text_is_ignored`, `test_parse_markers_reads_only_the_first_system_message`; `test_ingest.py::test_ingest_ignores_client_narrator_id` |
| Guest tokens reach only the guestbook family, and the two token forms are not interchangeable | REPRODUCIBLE | `test_calltoken.py::test_guest_and_narrator_tokens_not_interchangeable`; `test_guestbook.py::test_ingest_guest_lands_in_the_guestbook`, `test_ingest_guest_without_a_guestbook_never_falls_back` |
| The init secret never leaves the Sprite; the call-token key and the webhook bearer are derived subkeys | REPRODUCIBLE | `test_calltoken.py::test_derive_key_labels_separate_keys`; `test_routes.py::test_el_init_rejects_raw_init_secret`, `test_el_init_accepts_derived_webhook_secret` |
| The agent requires signed sessions; a browser call without a valid guest token is parked | REPRODUCIBLE | `test_agentcfg.py::test_agent_requires_a_signed_session`; `test_ingest.py::test_browser_call_without_a_signed_guest_token_is_parked` |
| The live agent runs with authentication on; `/api/call/session` returns a signed URL and the call's dynamic variables | VERIFIED-LIVE (29 Nov 2026) | a request to `/api/call/session` on the live Sprite answered with an ElevenLabs signed URL and the dynamic variables |
| A full spoken browser call connects and its story lands in the guestbook | VERIFIED-LIVE (29 Nov 2026) | one 89 s browser call on the production Sprite with a synthetic test voice as the caller (ElevenLabs conversation `conv_4601m8m1favrf3w8jq33ha59e7pr`, ended by Ibid after the goodbye); its story is ["Snowy Thanksgiving 1950"](https://ibid-b64qv.sprites.app/story/32) in the guestbook, with an ERA5 context footnote for Pittsburgh (19.6 cm of snow on 24 Nov 1950, 30.4 cm on the 25th) |
| A dashboard test call is refused or parked | VERIFIED-LIVE (pending) | not run on the live deployment yet; the check is deploy/README.md §5 step 5 (refused, or parked as `unsigned session` in `/api/admin/notes`) |
| Phone numbers are verified by name on a call Ibid placed: confirm at p ≥ 0.85; wrong number only at p ≥ 0.85 with confirm below 0.50; spouse or voicemail is not a wrong number; three calls without a result pause the narrator | REPRODUCIBLE | `test_calls.py::test_confirm_identity_verifies_phone`, `test_spouse_answering_does_not_deny`, `test_voicemail_does_not_deny`, `test_wrong_number_denies_and_keeps_files`, `test_three_unconfirmed_identity_calls_pause_narrator` |
| An identity call brings up no family stories, questions or relatives | REPRODUCIBLE | `test_brain.py::test_identity_call_context_has_no_recall_questions_or_steer`; `test_calls.py::test_verify_call_vars_carry_no_topic` |
| Inbound: a verified number gets its narrator, a shared verified line its household, anything else a guest; an unverified number is parked at ingest | REPRODUCIBLE | `test_routes.py::test_init_known_verified_caller_returns_narrator_vars`, `test_init_household_line_uses_household_narrator`, `test_init_unverified_caller_gets_guest_token`; `test_calls.py::test_inbound_unverified_number_parks` |
| An unknown phone number is a guest | REPRODUCIBLE | `test_ingest.py::test_phone_call_from_an_unknown_number_is_still_a_guest` |
| A parked call keeps its files and can be filed under a narrator by the operator | REPRODUCIBLE | `test_calls.py::test_wrong_number_denies_and_keeps_files`; `test_notes.py::test_unpark_files_the_call_under_the_chosen_narrator` |

## Memory, retellings and two versions

| Claim | Tier | Evidence |
|---|---|---|
| Same story: merge at p ≥ 0.85, ask the family at 0.50 to 0.85, new below 0.50; the best candidate wins | REPRODUCIBLE | `test_retell.py::test_merge_at_085`, `test_ask_band`, `test_ask_at_050`, `test_new_below_050`, `test_best_candidate_wins` |
| Candidates: up to 5 stories from the family's own namespace, score ≥ 0.35, reranked | REPRODUCIBLE | `src/ibid/pipeline/memory.py`; `test_pinecone.py::test_pinecone_search_filter_and_rerank_body` |
| The voice brain recalls up to three of this narrator's own active stories | REPRODUCIBLE | `test_brain.py::test_narrator_recall_only_their_active_stories`, `test_context_includes_recall_and_queue` |
| New details of a retelling go under "Told again" | REPRODUCIBLE | `test_retell.py::test_new_details`; `test_chapter.py::test_told_again_details` |
| Steering prefers family questions, then follow-ups on details not told yet | REPRODUCIBLE | `test_steer.py::test_steer_followups_fill_after_family_questions`, `test_steer_skips_already_asked` |
| Two versions only across different narrators, kept at p ≥ 0.80, rendered as a "Both kept" block | REPRODUCIBLE | `test_retell.py::test_two_versions_same_narrator_skipped`, `test_two_versions_keeps_only_high_p`; `test_chapter.py::test_two_versions_block` |
| Two versions are also checked when the family confirms a merge in `review.md`; a failed check never blocks the merge | REPRODUCIBLE | `test_boxsync.py::test_review_yes_between_two_narrators_records_two_versions`, `test_review_yes_merges_even_when_two_versions_fails`, `test_review_yes_by_the_same_narrator_checks_no_versions` |
| Guestbook stories are never merged or set against each other | REPRODUCIBLE | `test_guestbook.py::test_guestbook_retellings_are_always_new` |
| The June and Walt "Two versions" wording in the README | MODELED | fictional example in the renderer's exact format (`src/ibid/pipeline/chapter.py` `render`) |

## Footnotes

| Claim | Tier | Evidence |
|---|---|---|
| A claim is researched only when the route is not skip and confidence ≥ 0.60 | REPRODUCIBLE | `test_footnotes.py::test_route_low_confidence_skips`, `test_route_skip_label_never_acts` |
| supports at ≥ 0.70; contradicts only with no support and ≥ 0.85; support outranks contradiction | REPRODUCIBLE | `test_footnotes.py::test_supports_at_070`, `test_contradicts_needs_085`, `test_conflicting_evidence_never_contradicts`, `test_subthreshold_supports_blocks_contradicts` |
| Contradictions read "The record says: … remembers it differently"; *wrong*, *incorrect* and *false* never appear | REPRODUCIBLE | `test_footnotes.py::test_contradiction_wording_is_gentle`, `test_banned_word_in_excerpt_falls_back`, `test_banned_inflections_trigger_fallback`, `test_banned_narrator_name_is_replaced` |
| On the call the agent never corrects and never mentions footnotes or sources | REPRODUCIBLE | `test_agentcfg.py::test_prompt_carries_signed_call_marker_and_rules`; rules in `src/ibid/voice/agentcfg.py` |
| The loc.gov fallback reads the search page through Apify and never supports or contradicts | REPRODUCIBLE | `test_sources.py::test_newspapers_cloudflare_falls_back_to_apify`, `test_newspapers_fallback_source_is_loc_search`; `test_footnotes.py::test_loc_search_never_supports` |
| loc.gov answers scripted requests with a challenge | VERIFIED-LIVE (29 Nov 2026) | the optional `loc.gov reachability` row of `scripts/smoke.py` fails with a Cloudflare challenge, by design; the newspaper route falls back to Apify |
| ERA5 for Stroudsburg, 25 Nov 1971: 47.2 mm precipitation, 0.0 cm snowfall, max 2.2 °C, min 0 °C, grid cell at 135 m | REPRODUCIBLE | public URL: [Open-Meteo archive request](https://archive-api.open-meteo.com/v1/archive?latitude=40.9865&longitude=-75.1946&start_date=1971-11-25&end_date=1971-11-25&daily=precipitation_sum,snowfall_sum,temperature_2m_max,temperature_2m_min&timezone=America/New_York) |
| ERA5 for Stroudsburg, 18 Aug 1955: 80.1 mm | REPRODUCIBLE / VERIFIED-LIVE (29 Nov 2026) | same API for 1955-08-18; the `open-meteo archive 1955-08-18` row of `scripts/smoke.py` (it fails unless it reads 80.1 mm) read `ok` on the Sprite |
| A weather claim that names no place is looked up at the family's `Home:` from `family.md`, and the footnote says so; a place the narrator named wins; the Home reaches only the weather route | REPRODUCIBLE | `test_ingest.py::test_research_weather_without_a_place_uses_the_family_home_and_says_so`, `test_research_place_the_narrator_named_wins_over_home`, `test_research_home_reaches_only_the_weather_route` |
| Adding or changing the `Home:` line re-checks those weather claims on the next sync; removing it clears the Home | REPRODUCIBLE | `test_boxsync.py::test_home_added_in_box_footnotes_the_weather_after_the_next_sync`, `test_new_home_rechecks_weather_claims_without_a_place_or_record`, `test_home_line_removed_or_unusable_clears_the_home` |
| ERA5 for Stroudsburg, November 1971: 131.0 mm in total, wettest day 25 Nov (47.2 mm), snowiest day 10 Nov (1.0 cm) | REPRODUCIBLE / VERIFIED-LIVE (29 Nov 2026) | public URL: [Open-Meteo archive request for the month](https://archive-api.open-meteo.com/v1/archive?latitude=40.98676&longitude=-75.19462&start_date=1971-11-01&end_date=1971-11-30&daily=precipitation_sum,snowfall_sum,temperature_2m_max,temperature_2m_min&timezone=auto); the same figures in the live footnote on [/story/20](https://ibid-b64qv.sprites.app/story/20) |
| ERA5 footnotes keep the figures; prices convert with bundled BLS CPI-U to 2025 dollars | REPRODUCIBLE | `test_footnotes.py::test_era5_footnote_keeps_the_figure`; `test_sources.py::test_prices_inflation`, `test_cpi_table_complete`, `test_cpi_table_names_its_source` |
| Up to six claims per story; feelings and private family facts are not claims | REPRODUCIBLE | `test_footnotes.py::test_extract_caps_at_six`; instruction in `src/ibid/pipeline/claims.py` |

## Privacy

| Claim | Tier | Evidence |
|---|---|---|
| Held at p ≥ 0.50; the chapter goes to `Held for review/` | REPRODUCIBLE | `test_privacy.py::test_gate_holds_at_threshold`; `test_chapter.py::test_private_story_goes_to_held_folder`; `test_ingest.py::test_private_story_is_held_with_review` |
| "no" releases the story (research and chapter follow); "yes" keeps it held | REPRODUCIBLE | `test_boxsync.py::test_privacy_review_no_releases_and_requeues_research`, `test_privacy_review_yes_keeps_private` |
| A held story's claims are not researched | REPRODUCIBLE | `test_ingest.py::test_research_skips_private_story` |
| Held is sticky across merges; the question gets a new id when the held text changes; a stale tick releases nothing | REPRODUCIBLE | `test_boxsync.py::test_merge_keeps_held_content_private`; `test_review_rotation.py::test_stale_no_on_a_moved_privacy_question_releases_nothing`, `test_ingest_merge_into_private_story_rotates_its_privacy_question` |
| A published story that becomes held is replaced in `chapters/` by a placeholder; held chapters stay out of the book | REPRODUCIBLE | `test_chapter.py::test_publish_held_replaces_public_copy_with_placeholder`; `test_book.py::test_held_chapter_absent_from_compiled_source`; `test_publishing.py::test_book_skips_private_and_merged_story_files` |
| Held stories never appear in the public API, the live view or the public ledger | REPRODUCIBLE | `test_api.py::test_private_story_404_for_anonymous`, `test_anonymous_never_sees_privacy_reviews`, `test_anonymous_decisions_exclude_private_story_subjects`, `test_anonymous_disagreement_with_private_side_hidden`; `test_live.py::test_brain_publishes_guest_turns_only` |
| A held story's title is never used in a call opening | REPRODUCIBLE | code only, no dedicated test: `src/ibid/voice/calls.py` `last_topic` selects active stories |
| Private families are 404 to anonymous viewers; no response carries a phone number or a token | REPRODUCIBLE | `test_api.py::test_private_family_404_for_anonymous`, `test_no_phone_or_token_in_any_response` |
| Anonymous connector log: public family only, no Box, Fly Machines or call paths, ids redacted | REPRODUCIBLE | `test_api.py::test_anonymous_gateway_ledger_hides_private_and_unattributed`, `test_anonymous_gateway_allowlist_and_family_filter_both_apply`, `test_anonymous_gateway_paths_are_redacted` |
| Private families are 404 on the live Sprite | VERIFIED-LIVE (pending) | not part of the 29 Nov live checks; the check is deploy/README.md §8 (any private family is a 404 without the admin bearer) |
| Live view: guest calls into the guestbook only, registered refs, up to 3 viewers per call | REPRODUCIBLE | `test_guestbook.py::test_live_view_only_for_guestbook_guests`; `test_live.py::test_live_rejects_unregistered_ref`, `test_live_subscriber_caps` |
| Browser sessions: 10 a minute and 20 a day per address, 200 a day in total; failures do not count | REPRODUCIBLE | `test_routes.py::test_session_rate_limited`, `test_per_ip_daily_cap`, `test_failed_sessions_do_not_spend_global_budget`; limits in `src/ibid/voice/calls.py` `SessionLimiter` |
| Per-address limits use the real client address behind the Sprites proxy | VERIFIED-LIVE (29 Nov 2026) | admin `GET /api/debug/headers` through the public URL: the proxy overwrites `Sprite-Client-IP` (a forged value does not survive) and appends to `X-Forwarded-For`; the Sprite runs with `IBID_TRUST_PROXY_IP=true` and `IBID_PROXY_IP_HEADER=sprite-client-ip` |

## Box and the book

| Claim | Tier | Evidence |
|---|---|---|
| Ibid rewrites only its own untouched files, with `If-Match`; anything a person touched is left alone and noted | REPRODUCIBLE | `test_chapter.py::test_publish_refuses_on_human_edit`, `test_publish_maps_etag_conflict_to_pending`, `test_publish_refuses_unknown_existing_file`, `test_publish_refuses_without_stored_etag`; `test_publishing.py::test_chapter_human_edit_does_not_retry_and_enqueues_boxsync` |
| A removed chapter is never put back | REPRODUCIBLE | `test_chapter.py::test_publish_refuses_when_family_removed_file` |
| An edited chapter becomes the family's: corrections stored, new tellings appended below | REPRODUCIBLE | `test_boxsync.py::test_chapter_edit_records_correction_and_unblocks_publish`, `test_family_owned_chapter_gets_appended_not_rewritten` |
| An edited `Book.pdf` gets a dated copy beside it | REPRODUCIBLE | `test_publishing.py::test_book_job_writes_dated_copy_when_book_edited`, `test_book_job_never_overwrites_foreign_book` |
| `review.md` is rewritten only with `If-Match`; answers bind to the question's id and wording | REPRODUCIBLE | `test_boxsync.py::test_review_md_regenerated_with_if_match_and_412_skips`, `test_privacy_answer_on_stale_prompt_is_not_applied` |
| Merged stories get a placeholder (the connector cannot delete) | REPRODUCIBLE | `test_publishing.py::test_merged_story_public_copy_replaced_with_placeholder`; `test_smoke.py::test_smoke_write_cleans_up_pinecone_and_reuses_one_box_file` |
| The book includes the family's own pages and is typeset with Typst | REPRODUCIBLE | `test_publishing.py::test_book_includes_family_written_chapter`; `test_book.py::test_book_builds_pdf` (compiles a real PDF) |
| The word guard rejects edits that add, change or drop meaningful words | REPRODUCIBLE | `test_chapter.py::test_words_preserved_rejects_invented_fact`, `test_guard_rejects_number_change`, `test_guard_rejects_dropped_negation`, `test_edit_words_falls_back_on_guard_failure` |
| Box upload, download and new versions work through the connector | VERIFIED-LIVE (29 Nov 2026) | `scripts/smoke.py --write`, the `box` row read `ok`; the Hallorans' folder ([shared view-and-download link](https://app.box.com/s/spcu0k9yaat8bhsr5fa4fyyg2aveuhny)) holds the chapters, `family.md`, `questions.md`, `review.md`, `Book.pdf` and `Held for review/` |
| The family's Box edits are read back on the next sync | VERIFIED-LIVE (29 Nov 2026) | a `Home: Stroudsburg, Pennsylvania` line added to `family.md` gave the ERA5 footnote on [/story/20](https://ibid-b64qv.sprites.app/story/20) ("the family's home in family.md"), and a yes ticked in `review.md` merged June's telling into Walt's story. The Hallorans are fictional: these edits were made by the operator acting as the family, uploaded as new file versions through the Box API from the same Box account |

## Voice path

| Claim | Tier | Evidence |
|---|---|---|
| Buffer phrase after 600 ms without context, or 1.5 s without words; context gives up at 3 s | REPRODUCIBLE | `test_brain.py::test_buffer_phrase_when_context_slow`, `test_slow_recall_keeps_the_rest_of_the_context`, `test_context_failure_still_answers` |
| First token within 8 s and no 10 s gap, else a short apology; every reply ends with `[DONE]` | REPRODUCIBLE | `test_brain.py::test_stalled_first_token_times_out_to_apology`, `test_midstream_stall_times_out`, `test_error_midstream_still_done` |
| A locked database never delays the first chunk | REPRODUCIBLE | `test_brain.py::test_locked_db_does_not_delay_first_chunk`, `test_prepare_moves_gateway_log_and_jev_writes_to_the_writer` |
| Family data reaches the model framed as data, not instructions; tool calls pass through | REPRODUCIBLE | `test_brain.py::test_family_data_framed_as_data`, `test_tool_calls_pass_through` |
| The agent uses the Sprite as its custom LLM with a secret reference | REPRODUCIBLE | `test_agentcfg.py::test_custom_llm_points_at_sprite_with_secret_reference` |
| The brain answers on the live Sprite: 764 ms median to the first word of a reply | VERIFIED-LIVE (29 Nov 2026) | measured end to end from a laptop through the public URL, the Sprite and the gateway to Ollama Cloud (`glm-5.3-flash`, reasoning off), three turns: 988, 764 and 697 ms. ElevenLabs' speech recognition and speech are not included. A cold Sprite takes about 11 to 30 s to wake on the first request |
| ElevenLabs reaches `/llm` during a spoken call | VERIFIED-LIVE (29 Nov 2026) | every reply in the call above came from the Sprite's `/llm` endpoint (the agent's custom LLM), streamed from Ollama Cloud through the gateway |
| ElevenLabs reaches the init webhook `/hooks/el-init` | VERIFIED-LIVE (pending) | not configured: only phone calls use it, and this deployment has no phone line |

## Evals and tests

| Claim | Tier | Evidence |
|---|---|---|
| Targets were written before the first run and the README sentences match them | REPRODUCIBLE | `eval/TARGETS.md`; `test_eval_honest.py::test_render_constants_match_targets_md` |
| README numbers come only from `results/*.json`; incomplete runs are never judged against targets | REPRODUCIBLE | `test_eval_render.py::test_numbers_come_from_results_and_targets_are_judged`; `test_eval_honest.py::test_partial_run_targets_not_evaluable`, `test_limited_run_not_rendered_as_complete` |
| Every run is appended to `results/eval-runs.jsonl`; a rerun needs a reason | REPRODUCIBLE | `test_eval_log.py::test_run_log_appends_and_survives_run_id_reset`, `test_rerun_requires_reason` |
| No label or metadata from the answer key reaches any method | REPRODUCIBLE | `test_eval_honest.py::test_no_label_or_metadata_reaches_any_method` |
| Eval results | VERIFIED-LIVE (29 Nov 2026) | full runs against the live providers: `results/retell.json` (attempt 2, its reason printed with the numbers) and `results/footnotes.json` (attempt 1), rendered into the README by `scripts/render_readme_numbers.py`; every start and finish is in `results/eval-runs.jsonl` |
| The tests need no network and no keys | REPRODUCIBLE | `tests/fakes.py` and `respx` mocks; run `uv run pytest -q` offline |

## Demo family, story and estimates

| Claim | Tier | Evidence |
|---|---|---|
| The Hallorans are fictional; every persona fact is tagged real, fictional or derived, with a source | REPRODUCIBLE | `demo/halloran.yaml`; `test_demo.py::test_every_fact_is_tagged_and_sourced`, `test_personas_have_no_catfish_or_scans` |
| Simulated narrators talk to Ibid's real brain with a signed narrator token | REPRODUCIBLE | `test_demo.py::test_simulate_calls_the_real_brain_with_a_narrator_token`, `test_simulate_runs_turns_and_labels_the_result` |
| The demo is seeded on the live Sprite | VERIFIED-LIVE (29 Nov 2026) | [/family/hallorans](https://ibid-b64qv.sprites.app/family/hallorans) and [`/api/families/hallorans/stories`](https://ibid-b64qv.sprites.app/api/families/hallorans/stories); the [Box folder](https://app.box.com/s/spcu0k9yaat8bhsr5fa4fyyg2aveuhny) has chapters, a merged retelling, a two-versions block, the ERA5 footnote, `Book.pdf`, and June's held story in `Held for review/` |
| The opening scene: Walt's and June's Thanksgiving 1971 tellings end up in one story with two versions and an ERA5 footnote | VERIFIED-LIVE (29 Nov 2026) | [/story/20](https://ibid-b64qv.sprites.app/story/20) ([JSON](https://ibid-b64qv.sprites.app/api/stories/20)): both tellings in one story (Jev p 0.77, in the ask band; the family confirmed the merge in `review.md`); two versions on the weather, Walt snow and June rain, p 0.90; an ERA5 *context* footnote at Stroudsburg from the `Home:` line (November 1971: 131.0 mm, wettest day 25 Nov 47.2 mm, snowiest day 10 Nov 1.0 cm); a calendar footnote (*supports*) that Thanksgiving 1971 was Thursday 25 November. June's outage claim was looked up and got no footnote (Jev judged the record unrelated to the outage) |
| A full demo run (six conversations) costs about $2.04 and is capped at $2.50 | MODELED | `demo/cost.py`: deliberately pessimistic, unmeasured per-call rates |
| Eval costs | MODELED | estimates from per-call rates in `eval/common.py`; capped by `IBID_EVAL_MAX_USD` (default 2.00) |
| StoryCorps' Great Thanksgiving Listen has run since 2015 | REPRODUCIBLE | [storycorps.org](https://storycorps.org/discover/the-great-thanksgiving-listen/) |

## NOT-CLAIMED

- **Strong identity.** No one-time codes, no voice biometrics. A verified number means someone confirmed a name on a
  call Ibid placed, nothing more.
- **A live phone line.** This deployment has no phone number (a Twilio trial account without a verified caller ID).
  Outbound weekly calls, inbound calls and phone identity are built and tested with mocks, not verified live.
- **Real family edits in the demo.** The Hallorans are fictional and simulated. Their edits in Box (the `Home:` line
  in `family.md`, the yes/no ticks in `review.md`) were made by the operator acting as that family, uploaded as new
  file versions through the Box API from the same Box account. Ibid read them back exactly as it would a real
  family's edit.
- **Newspaper scans or articles.** loc.gov answers scripted requests with a challenge page, so no page images are
  fetched or shown, and a search-results page is never cited as an article.
- **That ERA5 equals a local gauge.** It is a gridded reanalysis; a footnote quotes it, it does not settle what fell
  on a particular street.
- **That an unfootnoted sentence is true.** No footnote means nothing was checked or nothing was found.
- **That the privacy gate catches everything.** It is a model's judgement with a low bar (0.50), backed by the
  family's review.
- **Medical, legal or financial advice.** Ibid asks about memories and files them; it advises on nothing.
- **Voice cloning.** The agent speaks with one voice the operator picks (`IBID_VOICE_ID`). Narrators' recordings are
  kept for the family archive and never used to make speech.
- **Transcription accuracy.** Speech-to-text is ElevenLabs'; Ibid makes no accuracy claim about it.
- **Latency beyond the one measurement.** 764 ms median to the first word of the brain's reply (three turns) is the
  only measured latency figure; it excludes ElevenLabs' speech recognition and speech (in the one live spoken call
  the gap between the caller stopping and Ibid speaking was about two seconds), and a sleeping Sprite adds 11 to 30 s
  on the first request. The rest of the voice path has bounds in code, not measurements.
- **That Ibid beats a plain LLM on retellings.** In retelling attempt 2 a single LLM yes/no also made 0 false merges,
  with higher recall (100% against 97.2%). Ibid's difference is a calibrated p and the ask-the-family band.
- **That Ibid confirms most true memories.** It confirms 32% of the claims the record supports and abstains on 65%
  of the 52; it prefers a context footnote, or none, to accusing anyone.
- **A spoken call by a real person on the live Sprite.** The one live spoken call used a synthetic test voice as the
  caller; the agent, the Sprite and the pipeline were live.
- **Real people in the demo.** The Hallorans and their calls are invented, and every phone number in the tests is a
  made-up 555 number.
- **Scale or high availability.** One Sprite, one SQLite file, one worker. On 29 November the production Sprite
  stayed cold for about an hour (502s) and recovered by itself; a second Sprite running the same code served
  meanwhile.
- **Regulatory compliance certifications** of any kind.
- **Self-serve deletion.** Forgetting a story or a narrator is an operator task today.
