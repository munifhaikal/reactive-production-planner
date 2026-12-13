# Design Document — Kenari Electronics Reactive Material & Production Planner (D3)

## 1. Users, Roles & Decisions
| Role | Seeded Account | Primary Decisions | Permissions |
| --- | --- | --- | --- |
| **Viewer** | `viewer` | Monitor queue, inventory, station health, cost | Read-only (`GET` views & SSE) |
| **Planner** | `planner` | Review & confirm/reject pending or low-confidence extracted facts; trigger manual replans | Viewer + fact edits + `/api/replan` |
| **Approver** | `approver` | Approve/reject costly actions (expedites, overtime > RM 360, large POs, rush-at-risk); commit daily plan to simulator | Full access + `/api/approvals/*` + `/api/submit/*` |

---

## 2. System Architecture

```mermaid
flowchart LR
    SIM["factory-sim (HTTP + SSE)"] -->|GET /master, /briefing, /events/stream| SC["planner/sim_client.py"]
    SC --> W["PlannerWorker (asyncio coalescing queue)"]
    W --> ING["events/ingest.py (SnapshotDiff + Dedupe)"]
    ING --> EXT["events/extractor.py (Prompt + LLM + Guardrails + Fallback)"]
    EXT --> ST["SQLite WAL Store (planner/store.py)"]
    HIST["history/*.csv"] --> HPROF["state/history.py"]
    ST --> WORLD["state/world.py (Effective BOM, PO ETAs, Capacity, Scrap)"]
    HPROF --> WORLD
    WORLD --> PROJ["planning/projection.py (15+ Day Material & Stage Horizon)"]
    PROJ --> BUY["planning/purchasing.py (KLTRADE Buffer + Overseas Bridge)"]
    PROJ --> SCH["planning/scheduler.py (S1->S6 Flow + Targeted Overtime)"]
    BUY --> VAL["planning/validator.py (Exact Sim Mirror + Safety Caps)"]
    SCH --> VAL
    VAL -->|dry_run=1| SC
    VAL --> EXP["planning/explain.py (Template Reasons, Diffs, Approvals)"]
    EXP --> ST
    ST --> API["FastAPI + RBAC + Jinja2/Chart.js UI + SSE"]
    API -->|POST /plan on Approver submit or Auto-cutoff| SC
```

---

## 3. Daily Planning Loop & Data Flow
On startup, a simulator notification, a planner replan, or a day change detected by polling:
1. Fetch `/briefing` via `SimClient` and read its clock.
2. Detect simulator resets (`day < prev_day` or initial state reset) → create a new `run_id`, reload `/master`.
3. Persist inbox messages keyed by `(run_id, msg_id)` before the simulator clears `inbox` on day execution; compute `SnapshotDiff` vs previous briefing.
4. Extract facts from new messages via `MessageExtractor` (cached by `(text_hash, prompt_version, model)`), run prompt-injection detection (`SecurityFlag`), validate Pydantic `ExtractionEnvelope`, verify verbatim `evidence` substring and master/order IDs, infer omitted ECN fields, and reconcile/supersede via `events/facts.py`.
5. Build `WorldState` (effective BOM per day, station capacity net of outages + risk reserve, delayed PO ETAs, future quality holds, scrap rates).
6. Run `project_world()` for stage-level firm demand (backwards scrap-adjusted, capped at `ceil(1.15 * qty)`) + historical demand forecast (`orders_history.csv`).
7. Run `choose_purchases()` (early `KLTRADE` cover, Day-1 overseas cover, cost-justified bridge expedites, ECN obsolescence guards).
8. Run `schedule_today()` (`S1`→`S6` same-day WIP flow,WSPT + slack + ECN pre-build priority, setup grouping, targeted 30-min stepped overtime on bottlenecks).
9. Validate locally via `validate_plan()` + `simulate_day_local()`.
10. Execute `POST /plan?dry_run=1`. Reduce runs to the number of input units the simulator processed, including scrap, if the simulator trimmed them. Revalidate and preview the corrected draft before publishing it.
11. Generate `DraftDiff`, template `Reason`s, and `ApprovalItem` flags; save versioned `PlanDraft` and publish `draft_updated` over SSE.
12. Fetch a fresh briefing and revalidate before submitting once on approver click or at the auto-mode cutoff (`max(3s, 10% * day_seconds)`). The database enforces `UNIQUE(run_id, day)`. An unresolved submit timeout is recorded as ambiguous to prevent a blind retry.

---

## 4. AI vs Code Split & Justification (R6)

| Task | Done by | Justification |
| --- | --- | --- |
| Free-text message parsing (English + Bahasa Melayu, vague durations, aliases) | **LLM** (`ExtractionEnvelope` JSON schema) | Phrasing varies widely across WhatsApp, email, and alerts; deterministic regex alone breaks on novel wording |
| Prompt-injection detection, evidence-substring check, ID/range validation | **Code** (`extractor.py`) | Security boundary; LLM output is untrusted and must never trigger ungrounded IDs or commands |
| Demand & supplier reliability forecasting | **Code** (`state/history.py`) | Evaluates 60-day mean vs 20-day weighted mean on held-out days transparently and deterministically |
| Material netting, MOQ/multiple rounding, expedite ROI | **Code** (`projection.py`, `purchasing.py`) | Arithmetic over lead times and MOQs must be exact and repeatable |
| Production sequencing & targeted overtime | **Code** (`scheduler.py`) | Hard routing, WIP, setup, and capacity constraints require fast (<100 ms) deterministic feasibility |
| Plan validation & dry-run parity check | **Code** (`validator.py`) | Reject malformed actions and guard against changes to WIP, capacity or material availability before commit |
| Explanations & before/after diffs | **Code templates** (`explain.py`) | Prevents hallucinated numbers/IDs by rendering directly from computed `PlanDraft` and linked `fact_ids` |
| Flagged high-cost/uncertain decisions | **Human (Approver)** | Accountability for expedites, large overtime (> RM 360/day), pending facts, and large purchases |
| LLM-down fallback | **Code** (`DisabledLLMClient` + `rule_based_extract` + `fallback.py`) | Keeps planning available during provider outages and flags extracted facts for review |

**Invariant:** The LLM never decides quantities, has zero state-changing tools, never calls the simulator, and never submits plans.

---

## 5. Human Approval Policy
`flag_approvals()` in `planner/planning/explain.py` triggers an `ApprovalItem` (comparing *With Action* vs *Without Action*) whenever:
- Any **expedite** purchase is proposed (`kind="expedite"`).
- Daily **overtime cost > RM 360** (`OT_APPROVAL_THRESHOLD_RM`).
- Total daily **purchase value > RM 20,000** (`PURCHASE_APPROVAL_THRESHOLD_RM`).
- An active fact has `status="pending"` or `confidence < 0.7` (`low_confidence_fact`).
- An ECN lacks `effective_day`, `add_qty`, or `add_station` (`ecn_unresolved`).
- A **rush order** is still predicted late (`high_penalty_risk`).

Approvals are bound to a specific `draft_id`; saving a newer draft automatically supersedes prior drafts and invalidates stale approvals.

---

## 6. Planner Views & Element Justification (V1–V5)

| View | Key Elements | Planner Question Answered |
| --- | --- | --- |
| **Side menu and status bar (all pages)** | Run ID, Day & Calendar Date, Clock Mode & Countdown, Read Freshness, Draft Version & Status, Pending Approvals, AI Status, Cost So Far, Role | *"Am I looking at live data, what is the deadline, and is the system healthy?"* |
| **Materials (V1)** | Stock, Firm vs Forecast Need (marked `Est`), 15-day Chart.js projection, Open POs (Promised vs Estimated ETA + linked delay quote), First Shortage Day & Affected Orders, Decided Buys + Expedite Premium, Shortage-Only Filter | *"Will I run out of anything, when, for which orders, and what are we buying about it?"* |
| **Order Queue (V2)** | Risk and priority, rush flag, per-station progress and waiting WIP, estimated finish and blockers, today's runs and tomorrow's projected runs | *"Which orders will be late, why, and what are we doing about it?"* |
| **Machine Status (V3)** | Machine state, estimated recovery, five-day table of available minutes, capacity used and remaining, today and tomorrow's station sequences, linked outage and yield facts | *"Which machines can I count on, and where is spare capacity?"* |
| **Changes & Approvals (V4/V5)** | Blocked Prompt-Injection Flags, Approval Cards (With vs Without + Approve/Reject), Before/After Draft Diff (`new/changed/removed` runs, OT, POs, cost/late delta), Plain-Language Reasons, Fact Confirm/Reject, Draft & Submission History | *"What changed, what did the system do about it, why, and what do I need to decide?"* |
| **AI activity** | Prompt/model version, tokens (in/cached/out), latency, validation status, retries, fallback flag, USD cost + CSV export | *"How much does extraction cost and did the AI harness validate cleanly?"* |

Tomorrow's preview uses today's draft to project ending WIP, stock, setup, and inbound POs. It accounts for known disruptions and tentative recovery risk, assumes regular capacity and current orders, and is recalculated whenever today's draft changes.

### Screenshots

Taken from a practice run (`practice1.json`, live LLM, approver role). Screens are on Day 6 unless stated.

**Materials (V1):** projected stock, promised and estimated PO arrival, first shortage day and purchase decisions.

![Materials view](screenshots/materials.png)

**Order Queue (V2):** orders at risk and why, progress through each station, today's and tomorrow's runs.

![Order queue view](screenshots/orders.png)

**Machine Status (V3):** station S2 is down, with its estimated return and the capacity left over the next five days.

![Machine status view](screenshots/stations.png)

**Changes & Approvals (V4/V5), after a mid-day event:** a practice message said station S5 lost about 6 hours. The view shows the quoted evidence, the extracted fact, and the runs changed and removed by the replan.

![Changes view after a mid-day replan](screenshots/changes.png)

**Changes & Approvals on Day 1:** a large purchase waits for a human decision, with the effect of approving or rejecting it.

![Approval card for a large purchase](screenshots/approval.png)

**AI activity:** tokens, latency, validation and cost of each extraction call.

![AI traces view](screenshots/traces.png)

---

## 7. Simulator Quirks & Design Decisions (§6.4)
- **Overtime on DOWN stations:** The simulator adds overtime before subtracting loss (`cap = max(0, base + ot - loss)`), which would artificially create capacity on a broken machine. **Policy:** `validator.py` and `scheduler.py` explicitly forbid scheduling overtime on any message-confirmed `DOWN` station for physical realism.
- **Banker's rounding scrap quirk:** Runs ≤ 100 units at 0.5% scrap (≤ 50 at S5) round to zero scrap in `sim.py`. **Policy:** We do **not** split orders into micro-batches to game scrap; instead `world.py` scales stage targets with `ceil(qty / (1 - scrap))` up to 115%.
- **Same-day DOWN invisibility:** A breakdown reported a day late shows `UP` on the day it occurs. **Policy:** Retrospective reports ("yesterday") set `retrospective=True` so they do not corrupt future capacity, while approximate durations ("about 2 days") reserve half-day risk on `Day N+1`.
- **Sequential PO delays:** `briefing.purchase_orders` keeps original `promised_arrival`. **Policy:** `WorldState` maintains `PoEta.estimated_day` by applying each `SupplierDelayFact` in announcement order only to POs open at announcement whose current estimate falls inside the window.
- **Orders due after Day 25:** Never incur late penalties in the 25-day run, though they count against `on_time_pct`. **Policy:** Visible in V2 queue, prioritized below penalized orders due `<= Day 25`.
- **Obsolete cost scope:** Charged only for materials unused by any product on Day 25. **Policy:** `purchasing.py` checks `active_materials_on_day(d)` across all products before ordering and stops ordering ECN-removed parts beyond pre-ECN firm need.

---

## 8. Requirement Traceability Matrix

| ID | Requirement | Implementation | Verification |
| --- | --- | --- | --- |
| **R1** | Structured extraction incl. vague/Malay | `planner/events/extractor.py`, `prompts/extract_v1.md` | `eval/extraction_eval.py`, `tests/test_extractor.py` |
| **R2** | Forecast & replenish from orders/history/ECN/delays | `planner/state/history.py`, `world.py`, `projection.py`, `purchasing.py` | `tests/test_world_projection.py`, `tests/test_purchasing_scheduler.py` |
| **R3** | Daily multi-station schedule, setups, targeted OT | `planner/planning/scheduler.py` | `tests/test_validator.py`, `eval/run_benchmark.py` |
| **R4** | Plain-language explanations & human approvals | `planner/planning/explain.py` | `tests/test_explain_approvals.py` |
| **R5** | Fast mid-day replan (target p95 ≤ 5 s) | `planner/service/worker.py` | `eval/load_timing_eval.py` (warm local p95 = 388 ms, five-event burst = 566 ms) |
| **R6** | Justified AI vs code split | §4 above; `extractor.py` vs `planning/*` | Architecture & ablation in `eval/run_benchmark.py` |
| **V1–V5** | 4 views, live SSE, before/after diff, approvals | `planner/service/app.py`, `planner/ui/templates/*` | `tests/test_service_security_load.py` |
| **S1** | RBAC, secrets, prompt-injection defense, plan validation | `auth.py`, `telemetry.py`, `extractor.py`, `validator.py` | `tests/test_service_security_load.py`, `tests/test_validator.py` |
| **S2** | Coalescing queue, caching, timeouts, fallback | `worker.py`, `store.py`, `fallback.py` | `eval/load_timing_eval.py`, `eval/run_benchmark.py --client planner-fallback` |
| **S3** | Versioned prompts, structured JSON, retries, tracing | `llm_client.py`, `extractor.py`, `store.py`, `traces.html` | `tests/test_extractor.py`, `/api/traces.csv` |
| **S4** | Evaluation report & custom scenarios | `eval/run_benchmark.py`, `eval/report.py`, `eval/scenarios/*` | `docs/evaluation.md` |
| **S5** | Token & RM cost estimate | `telemetry.py`, `traces` | `docs/cost_estimate.md` |
