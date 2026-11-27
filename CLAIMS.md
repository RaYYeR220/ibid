# Claims

Every public statement in [README.md](README.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), tagged by the
evidence behind it.

| Tier | Meaning |
|---|---|
| **REPRODUCIBLE** | Anyone can check it from this repository without accounts: a test (`uv run pytest -q <file>::<test>`), a script, a line of code, or a public URL. |
| **VERIFIED-LIVE** | Checked on the live deployment. Every live check is **pending a live run**; the exact check from [deploy/README.md](deploy/README.md) is listed with it. |
| **MODELED** | An estimate, a design intent, or fictional demo content. Not a measurement. |
| **NOT-CLAIMED** | Something Ibid does not do or does not say. Listed at the end. |

Test paths below are under `tests/`. At the commit that added this file the whole suite gave
`792 passed, 4 skipped` (`uv run pytest -q`; the four skipped tests need POSIX file modes or bash).

## Fly.io Sprite, connectors and the job queue

| Claim | Tier | Evidence |
|---|---|---|
| No provider key is stored on the Sprite; every provider call goes through the Sprites gateway and the client never sends an `Authorization` header | REPRODUCIBLE | `test_gateway.py::test_no_authorization_header_sent`, `test_url_includes_connection_id`; `deploy/README.md` stores nothing secret; `src/ibid/config.py` `Secrets` holds only Ibid's own four random secrets |
| Every connector answers through the gateway from the Sprite | VERIFIED-LIVE (pending) | deploy/README.md §4: `scripts/smoke.py` on the Sprite, every required row reads `ok`; `--write` adds Pinecone upsert/search and Box upload/download/version |
| Every connector call is logged (provider, method, path without query string, status, ms, family) | REPRODUCIBLE | `test_gateway.py::test_every_call_logged`, `test_path_query_string_stripped_in_log`, `test_gateway_rows_stamped_with_current_family` |
| Connection ids are discovered from the gateway list and cached; explicit ids win | REPRODUCIBLE | `test_gateway.py::test_discover_parses_list`, `test_explicit_ids_win_over_discovered`, `test_new_client_loads_stored_ids` |
| Checkpoints `before:ingest:<call>`, `after-call:<call>`, `before:merge:<review>` | REPRODUCIBLE | `test_ingest.py::test_ingest_end_to_end_with_fakes`, `test_boxsync.py::test_review_yes_merges_story`, `test_sprite.py::test_checkpoint_parses_last_ndjson_line` |
| Checkpoints appear on the live Sprite | VERIFIED-LIVE (pending) | deploy/README.md §8: `GET $URL/api/computer` lists checkpoints (names with the admin bearer) |
| Ibid never restores a checkpoint itself | REPRODUCIBLE | code: `src/ibid/sprite.py` has only `checkpoint` and `list_checkpoints` |
| An hourly scheduled Machine posts to `/hooks/wake`; the wake only queues work | REPRODUCIBLE | `test_flymachines.py::test_waker_machine_config`, `test_waker_idempotent`; `test_routes.py::test_wake_never_runs_jobs_inline`, `test_wake_requires_secret` |
| The waker exists and fires | VERIFIED-LIVE (pending) | deploy/README.md §6: `POST $URL/api/setup/waker` returns the app and machine id; `last_wake_unix` in `GET $URL/api/computer` advances within the hour |
| The worker keeps the Sprite awake while jobs are pending (task expires after 300 s, renewed every 60 s) and lets it sleep when idle | REPRODUCIBLE | `test_sprite.py::test_keepawake_creates_renews_deletes`; `test_jobs.py::test_run_releases_keep_awake_when_idle`, `test_a_retry_backing_off_keeps_the_sprite_awake` |
| Jobs retry up to 3 attempts; jobs left running by a dead worker are requeued; a locked database never stops the loop | REPRODUCIBLE | `test_jobs.py::test_retry_then_dead_after_3`, `test_requeue_running_after_crash`, `test_run_survives_locked_queue` |
| Conversations are polled every 30 s while a call was active in the last 15 minutes | REPRODUCIBLE | `test_jobs.py::test_poll_scheduled_at_start_and_while_brain_active` |

## Calls and identity

| Claim | Tier | Evidence |
|---|---|---|
| Weekly calls on the family's day and hour in the narrator's time zone, never within six days, never paused narrators, never anyone in the guestbook | REPRODUCIBLE | `test_schedule.py::test_due_respects_timezone`, `test_not_due_within_6_days`, `test_due_skips_paused_narrators`; `test_guestbook.py::test_guestbook_narrators_never_scheduled` |
| An outbound call never rings twice; a definite refusal retries, an uncertain failure does not | REPRODUCIBLE | `test_calls.py::test_timeout_after_send_does_not_redial`, `test_worker_death_after_post_does_not_redial`, `test_4xx_rejection_clears_dialing_marker` |
| Outbound and inbound phone calls connect | VERIFIED-LIVE (pending) | deploy/README.md §5 step 5: inbound and outbound phone calls connect with authentication on |
| Every opening says the call is recorded; guests are told it may appear on a public page and in a public book | REPRODUCIBLE | `test_agentcfg.py::test_every_opening_says_the_call_is_recorded`; text in `src/ibid/voice/agentcfg.py` |
| Narrator tokens are HMAC-signed, live 2 hours and are checked again against the call's start | REPRODUCIBLE | `test_calltoken.py::test_calltoken_rejects_tampered_and_expired`; `test_calls.py::test_narrator_token_ttl_2h`; `test_ingest.py::test_ingest_parks_expired_token_at_call_time` |
| Text a caller sends that names a narrator is ignored; only a signed token counts | REPRODUCIBLE | `test_brain.py::test_forged_narrator_id_text_is_ignored`, `test_parse_markers_reads_only_the_first_system_message`; `test_ingest.py::test_ingest_ignores_client_narrator_id` |
| Guest tokens reach only the guestbook family, and the two token forms are not interchangeable | REPRODUCIBLE | `test_calltoken.py::test_guest_and_narrator_tokens_not_interchangeable`; `test_guestbook.py::test_ingest_guest_lands_in_the_guestbook`, `test_ingest_guest_without_a_guestbook_never_falls_back` |
| The init secret never leaves the Sprite; the call-token key and the webhook bearer are derived subkeys | REPRODUCIBLE | `test_calltoken.py::test_derive_key_labels_separate_keys`; `test_routes.py::test_el_init_rejects_raw_init_secret`, `test_el_init_accepts_derived_webhook_secret` |
| The agent requires signed sessions; a browser call without a valid guest token is parked | REPRODUCIBLE | `test_agentcfg.py::test_agent_requires_a_signed_session`; `test_ingest.py::test_browser_call_without_a_signed_guest_token_is_parked` |
| A browser session connects, and a dashboard test call is refused or parked | VERIFIED-LIVE (pending) | deploy/README.md §5 step 5: a session from `/api/call/session` connects; a dashboard test call is refused, or parked as `unsigned session` in `/api/admin/notes` |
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
| loc.gov answers scripted requests with a challenge | VERIFIED-LIVE (pending) | deploy/README.md §4: the optional `loc.gov reachability` row of `scripts/smoke.py` |
| ERA5 for Stroudsburg, 25 Nov 1971: 47.2 mm precipitation, 0.0 cm snowfall, max 2.2 °C, min 0 °C, grid cell at 135 m | REPRODUCIBLE | public URL: [Open-Meteo archive request](https://archive-api.open-meteo.com/v1/archive?latitude=40.9865&longitude=-75.1946&start_date=1971-11-25&end_date=1971-11-25&daily=precipitation_sum,snowfall_sum,temperature_2m_max,temperature_2m_min&timezone=America/New_York) |
| ERA5 for Stroudsburg, 18 Aug 1955: 80.1 mm | REPRODUCIBLE / VERIFIED-LIVE (pending) | same API for 1955-08-18; deploy/README.md §4: the `open-meteo archive 1955-08-18` row of `scripts/smoke.py` fails unless it reads 80.1 mm |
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
| Private families are 404 on the live Sprite | VERIFIED-LIVE (pending) | deploy/README.md §8: any private family is a 404 without the admin bearer |
| Live view: guest calls into the guestbook only, registered refs, up to 3 viewers per call | REPRODUCIBLE | `test_guestbook.py::test_live_view_only_for_guestbook_guests`; `test_live.py::test_live_rejects_unregistered_ref`, `test_live_subscriber_caps` |
| Browser sessions: 10 a minute and 20 a day per address, 200 a day in total; failures do not count | REPRODUCIBLE | `test_routes.py::test_session_rate_limited`, `test_per_ip_daily_cap`, `test_failed_sessions_do_not_spend_global_budget`; limits in `src/ibid/voice/calls.py` `SessionLimiter` |
| Per-address limits use the real client address behind Fly's proxy | VERIFIED-LIVE (pending) | deploy/README.md §4: admin `GET /api/debug/headers`, then `IBID_TRUST_PROXY_IP=true` if `fly-client-ip` is set |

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
| Box upload, download and new versions work through the connector | VERIFIED-LIVE (pending) | deploy/README.md §4: `scripts/smoke.py --write`, the `box` row reads `ok` |

## Voice path

| Claim | Tier | Evidence |
|---|---|---|
| Buffer phrase after 600 ms without context, or 1.5 s without words; context gives up at 3 s | REPRODUCIBLE | `test_brain.py::test_buffer_phrase_when_context_slow`, `test_slow_recall_keeps_the_rest_of_the_context`, `test_context_failure_still_answers` |
| First token within 8 s and no 10 s gap, else a short apology; every reply ends with `[DONE]` | REPRODUCIBLE | `test_brain.py::test_stalled_first_token_times_out_to_apology`, `test_midstream_stall_times_out`, `test_error_midstream_still_done` |
| A locked database never delays the first chunk | REPRODUCIBLE | `test_brain.py::test_locked_db_does_not_delay_first_chunk`, `test_prepare_moves_gateway_log_and_jev_writes_to_the_writer` |
| Family data reaches the model framed as data, not instructions; tool calls pass through | REPRODUCIBLE | `test_brain.py::test_family_data_framed_as_data`, `test_tool_calls_pass_through` |
| The agent uses the Sprite as its custom LLM with a secret reference | REPRODUCIBLE | `test_agentcfg.py::test_custom_llm_points_at_sprite_with_secret_reference` |
| ElevenLabs reaches `/llm` and the init webhook on the live Sprite | VERIFIED-LIVE (pending) | deploy/README.md §5 steps 3 and 4, then a call that connects |

## Evals and tests

| Claim | Tier | Evidence |
|---|---|---|
| Targets were written before the first run and the README sentences match them | REPRODUCIBLE | `eval/TARGETS.md`; `test_eval_honest.py::test_render_constants_match_targets_md` |
| README numbers come only from `results/*.json`; incomplete runs are never judged against targets | REPRODUCIBLE | `test_eval_render.py::test_numbers_come_from_results_and_targets_are_judged`; `test_eval_honest.py::test_partial_run_targets_not_evaluable`, `test_limited_run_not_rendered_as_complete` |
| Every run is appended to `results/eval-runs.jsonl`; a rerun needs a reason | REPRODUCIBLE | `test_eval_log.py::test_run_log_appends_and_survives_run_id_reset`, `test_rerun_requires_reason` |
| No label or metadata from the answer key reaches any method | REPRODUCIBLE | `test_eval_honest.py::test_no_label_or_metadata_reaches_any_method` |
| Eval results | VERIFIED-LIVE (pending) | `eval/README.md`: pilots, then full runs, then `scripts/render_readme_numbers.py`. None run yet; the README says "not run yet" |
| The tests need no network and no keys | REPRODUCIBLE | `tests/fakes.py` and `respx` mocks; run `uv run pytest -q` offline |

## Demo family, story and estimates

| Claim | Tier | Evidence |
|---|---|---|
| The Hallorans are fictional; every persona fact is tagged real, fictional or derived, with a source | REPRODUCIBLE | `demo/halloran.yaml`; `test_demo.py::test_every_fact_is_tagged_and_sourced`, `test_personas_have_no_catfish_or_scans` |
| Simulated narrators talk to Ibid's real brain with a signed narrator token | REPRODUCIBLE | `test_demo.py::test_simulate_calls_the_real_brain_with_a_narrator_token`, `test_simulate_runs_turns_and_labels_the_result` |
| The demo is seeded on the live Sprite | VERIFIED-LIVE (pending) | deploy/README.md §7b: the Box folder `Ibid — The Hallorans (fictional demo)` has chapters, a merged retelling, a two-versions block, the ERA5 footnotes and `Book.pdf` with the fictional label |
| The opening scene: Walt's and June's Thanksgiving 1971 tellings end up in one chapter with two versions and an ERA5 footnote | MODELED | what the demo run is built to show; the merge and the verdict are Jev's live decisions. Check after the run: `GET <LIVE_URL>/api/families/hallorans/stories` |
| A full demo run costs about $1.70 and is capped at $2.00 | MODELED | `demo/cost.py`: deliberately pessimistic, unmeasured per-call rates |
| Eval costs | MODELED | estimates from per-call rates in `eval/common.py`; capped by `IBID_EVAL_MAX_USD` (default 2.00) |
| StoryCorps' Great Thanksgiving Listen has run since 2015 | REPRODUCIBLE | [storycorps.org](https://storycorps.org/discover/the-great-thanksgiving-listen/) |

## NOT-CLAIMED

- **Strong identity.** No one-time codes, no voice biometrics. A verified number means someone confirmed a name on a
  call Ibid placed, nothing more.
- **Newspaper scans or articles.** No page images are fetched or shown, and a search-results page is never cited as
  an article.
- **That ERA5 equals a local gauge.** It is a gridded reanalysis; a footnote quotes it, it does not settle what fell
  on a particular street.
- **That an unfootnoted sentence is true.** No footnote means nothing was checked or nothing was found.
- **That the privacy gate catches everything.** It is a model's judgement with a low bar (0.50), backed by the
  family's review.
- **Medical, legal or financial advice.** Ibid asks about memories and files them; it advises on nothing.
- **Voice cloning.** The agent speaks with one voice the operator picks (`IBID_VOICE_ID`). Narrators' recordings are
  kept for the family archive and never used to make speech.
- **Transcription accuracy.** Speech-to-text is ElevenLabs'; Ibid makes no accuracy claim about it.
- **Latency figures.** The voice path has bounds in code; no time-to-first-token or end-to-end latency is published
  until the live smoke test measures one.
- **Eval results.** None yet. Targets are pre-registered; numbers appear only from real runs.
- **Real people in the demo.** The Hallorans and their calls are invented, and every phone number in the tests is a
  made-up 555 number.
- **Scale or high availability.** One Sprite, one SQLite file, one worker.
- **Regulatory compliance certifications** of any kind.
- **Self-serve deletion.** Forgetting a story or a narrator is an operator task today.
