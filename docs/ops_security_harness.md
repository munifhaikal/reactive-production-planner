# Security, Load Management & AI Harness Notes (D5)

This document details the controls implementing Requirements **S1**, **S2**, and **S3**, along with executable verification evidence.

---

## 1. Security Controls (S1)

| Area | Implementation | Code Location | Verification Evidence |
| --- | --- | --- | --- |
| **Role-Based Access Control (RBAC)** | Signed session cookies (`itsdangerous.URLSafeTimedSerializer`, `httponly`, `samesite="lax"`). Three roles (`viewer`, `planner`, `approver`) enforced server-side via `ViewerDep`, `PlannerDep`, `ApproverDep`. | `planner/service/auth.py`, `planner/service/app.py` | `tests/test_service_security_load.py::test_rbac_viewer_planner_approver_and_ui_routes` verifies `viewer` receives HTTP `403` on `/api/replan`, `/api/approvals/*`, `/api/submit/*`, and `planner` receives `403` on `/api/submit/*`. |
| **Secrets Management & Log Redaction** | `.env` is ignored by Git and `.env.example` holds placeholders. Controls-off mode uses a private session signing key and role passwords from the environment. Public demo accounts are practice-only. The redaction filter masks common API key and bearer-token patterns. | `.env.example`, `planner/config.py`, `planner/service/auth.py`, `planner/telemetry.py` | The controls-off integration test rejects demo credentials, signs in with the configured role, and exercises the approved submission path. |
| **Prompt-Injection Defense** | 1) Message wrapped in untrusted delimiter `<<<{text}>>>` with explicit system instruction prohibiting command execution; 2) Regex detector blocks English/Malay override patterns (`ignore previous instructions`, `abaikan arahan`, `SYSTEM:`, `submit now`, embedded plan JSON) and logs `SecurityFlag`; 3) Hostile clauses stripped before fallback while preserving legitimate facts in mixed messages; 4) Strict Pydantic schema (`extra="forbid"`) + verbatim `evidence` substring check + master/order ID whitelist. LLM has **zero state-changing tools**. | `planner/events/prompts/extract_v1.md`, `planner/events/extractor.py` | `eval/extraction_eval.py --mode mock` achieves **100.0% (6/6)** injection block rate with 0 malicious actions; `tests/test_service_security_load.py::test_live_mode_blocks_practice_and_hostile_injection_flagged` verifies end-to-end worker blocking. |
| **Outgoing Plan Validation** | Every plan passes `validate_plan()` before preview or submit: checks day match, open orders, valid route stations, positive integer quantities, 115% cap, WIP precedence, capacity, material stock, overtime `0..120` (forbidding overtime on confirmed `DOWN` stations), valid supplier pairs, and purchase/expedite safety caps (`MAX_PURCHASE_VALUE_RM`, `MAX_EXPEDITE_PREMIUM_RM`). | `planner/planning/validator.py` | `tests/test_validator.py::test_local_predictor_matches_simulator_dry_run_50_random_plans` passes 50/50 exact parity; `test_validator_rejects_overtime_on_down_station_and_caps` passes. |
| **Practice Controls Isolation** | `SimClient` / `AsyncSimClient` raise `PermissionError` and `/api/practice/inject` returns HTTP `403` whenever `PRACTICE_MODE=false` or `LIVE_MODE=true`. | `planner/sim_client.py`, `planner/service/app.py` | `tests/test_sim_client.py::test_sim_client_practice_mode_guard` and `test_live_mode_blocks_practice_and_hostile_injection_flagged` pass. |

---

## 2. Load Management & Replan Latency (S2, R5)

| Mechanism | Design | Verification Evidence |
| --- | --- | --- |
| **Single-Queue Event Coalescing** | `PlannerWorker` uses an `asyncio.Event`, a 60 ms coalescing window and `_replan_lock`. A burst can share one replan against the latest briefing. | The local mock harness injected five events and verified all five in the rendered Changes page within **566 ms**. |
| **Multi-Viewer Read Sharing & SSE** | Sessions share saved drafts from the worker and SQLite. The broadcaster distributes draft, clock, and submission events without a separate replan per session. | Each of the three concurrent SSE subscribers received 13 draft updates in the local harness. |
| **Measured Replan Latency (R5 Target: p95 ≤ 5 s)** | Across 10 warm replans with three SSE subscribers, **p50 = 262 ms**, **p95 and max = 388 ms** through worker snapshot publication. | [Timing results](../eval/results/load_timing_summary.json) |
| **Atomic Day-Level Submission Lock & Stale Protection** | Fetch a fresh briefing before final validation and compare the briefing again after preview. A new change invalidates the draft even if the replan worker has yet to consume it. The database enforces one lock per run and day. | `test_new_outage_blocks_stale_submit_and_updates_tomorrow_views` and `test_concurrent_double_submit_produces_single_submission`. |
| **Caching, Timeouts & Graceful Fallback** | `/master` cached per run; `history/*.csv` cached via `@lru_cache`; extractions cached in SQLite `extraction_cache(text_hash, prompt_version, model)`. Timeouts: simulator `5s`, LLM `8s`, total replan budget `20s`. LLM failure falls back to `rule_based_extract` (facts marked `pending`) + `fallback.py`. | `tests/test_extractor.py::test_fallback_mode_marks_facts_pending_and_blocks_hostile`, `eval/run_benchmark.py --client planner-fallback`. |
| **Auto-Mode Cutoff & Timeout Recovery** | The worker submits at `seconds_left <= max(3s, 10% * day_seconds)`. A fallback omits expedited orders and overtime and defers buys above the approval threshold. It records the actual payload used. An unresolved timeout preserves the day-level lock with an ambiguous status. Controls-off reads clock state from the briefing. | `test_auto_cutoff_records_fallback_without_unapproved_spend`, `test_live_commit_timeout_after_auto_day_rollover_is_ambiguous` and the controls-off rehearsal in the evaluation report. |

---

## 3. AI Harness (S3)

- **Versioned Prompts:** Stored under `planner/events/prompts/extract_v1.md`; every `Fact` and `Trace` records `prompt_version`, `schema_version`, `extractor_version`, and `model`.
- **Structured Output & Validation:** Pydantic v2 `ExtractionEnvelope` (`ConfigDict(extra="forbid")`) JSON schema enforced on provider responses; verified by `evidence` substring check, ID whitelists, and day/qty bounds.
- **Bounded Retries:** 1 retry on schema/JSON validation failure (feeding back the validation error), 1 retry on transient provider outage, then deterministic fallback.
- **Tracing & Export:** Every extraction call writes a `Trace` row (`trace_id`, `prompt_version`, `model`, `input_tokens`, `output_tokens`, `cached_tokens`, `duration_ms`, `validation`, `retries`, `fallback_used`, `error`) viewable at `/traces` and downloadable via `/api/traces.csv`.
