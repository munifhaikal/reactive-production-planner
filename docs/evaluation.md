# Evaluation Report (S4, D6)

## Submission rehearsal, 12 Dec 2026

The updated planner completed all 25 days on both supplied scenarios and all three custom scenarios. The fresh manual benchmark used the in-process mock extractor with the same planning and validation path as the application. The five-scenario total was **RM 180,846.33**, a **41.8% reduction** from the saved baseline total. All five runs recorded zero official material shortages, zero validation errors and zero simulator-trimmed or invalid committed runs.

| Scenario | Saved baseline | Fresh planner score | On-time rate | Completed / total |
| --- | ---: | ---: | ---: | ---: |
| Practice 1 | RM 60,669.20 | RM 39,524.00 | 65.6% | 57 / 64 |
| Practice 2 | RM 63,309.82 | RM 35,250.31 | 85.5% | 60 / 62 |
| Custom cancellation and conflict | RM 58,597.43 | RM 32,967.82 | 65.6% | 57 / 64 |
| Custom Malay and hostile message | RM 65,063.10 | RM 36,484.31 | 80.6% | 60 / 62 |
| Custom burst and ECN | RM 62,975.87 | RM 36,619.89 | 69.7% | 58 / 66 |

With practice endpoints disabled, the automated Practice 2 rehearsal also completed all 25 days in auto mode with a four-second simulated day and scored **RM 35,250.31**. The four-second benchmark submits as soon as its validated draft is ready. The interactive planner uses its documented approval cutoff. Its controls-off approval and submission flow is covered by a separate integration test.

Evidence files are under [eval/results](../eval/results/). The fresh manual files start with `20261212T092934Z_planner-full`. The controls-off auto file is [Practice 2 auto](../eval/results/20261212T093157Z_planner-full_practice2.json). The fresh provider attempts fell back for every message and incurred zero reported token usage. The live-model and token figures below come from the earlier saved successful provider runs. A fresh provider run requires approval to send the scenario messages to the configured API. The grader's unseen run remains to be performed against the supplied endpoint.

## 1. Setup and versions
- **Simulator:** `factory-sim/`, unmodified. 25 working days, costs in RM.
- **Planner:** `0.1.0`, prompt `extract_v1`, schema `1.0`. Python 3.12, FastAPI, Pydantic 2, SQLite in WAL mode.
- **Live LLM:** OpenAI `gpt-6-luna` via `planner/llm_client.py` (`LLM_PROVIDER=openai`). All live numbers below come from saved files in `eval/results/`.
- **Clients compared** (`eval/run_benchmark.py --client ...`):

| Client | What it does |
| --- | --- |
| `baseline` | The supplied `baseline_client.py` logic. No messages, no overtime, no expedite |
| `planner-no-msg` | Full planner on structured `/briefing` data only. Messages ignored |
| `planner-fallback` | Messages read by the English and Malay keyword rules only (LLM disabled). Facts marked `pending` |
| `planner-full` | Keyword rules routed through the LLM validation path (`MockLLMClient`). A plumbing test, not an AI result. Scores equal `planner-fallback` by construction |
| `planner-live` | Real `gpt-6-luna` calls for every message, end to end |

Each benchmark result file contains the full day logs, LLM call telemetry (calls, fallbacks, retries, tokens from the API `usage` field) and every extracted fact, so any two runs can be compared message by message.

## 2. Results (manual mode, all 25 days)

| Scenario | baseline | planner-no-msg | planner-fallback | planner-live | live vs baseline | live on-time (completed / total in parentheses) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| practice1 | RM 60,669.20 | RM 48,930.87 | RM 39,524.00 | **RM 39,524.00** | -34.9% | 65.6% (57/64) |
| practice2 | RM 63,309.82 | **RM 32,740.27** | RM 35,250.31 | RM 35,250.31 | -44.3% | 85.5% (60/62) |
| custom_cancel_conflict | RM 58,597.43 | RM 42,282.25 | **RM 32,967.97** | RM 35,604.88 | -39.2% | 68.8% (60/64) |
| custom_malay_hostile | RM 65,063.10 | **RM 35,315.06** | RM 36,484.39 | RM 36,484.39 | -43.9% | 80.6% (60/62) |
| custom_burst_ecn | RM 62,975.87 | RM 48,533.26 | RM 36,619.89 | **RM 36,619.89** | -41.9% | 69.7% (58/66) |
| **Total, 5 scenarios** | **RM 310,615.42** | **RM 207,801.71** | **RM 180,846.56** | **RM 183,483.47** | **-40.9%** | |

- **Repeatability:** `planner-live` was run twice on all five scenarios (`20261209T065636Z_*` and `20261209T070127Z_*`). Both runs gave identical costs to the cent.
- **Official shortages:** 0 in every planner run (baseline: 18, 2, 17, 2 and 19).
- **Historical validation errors:** The saved live runs recorded zero invalid runs. Practice 1 and custom_malay_hostile each recorded one trimmed S6 request on Day 11. The updated validation preserves processed input including scrap when trimming a run to the preview. The fresh local runs recorded zero trimmed committed runs.
- **Purchase spend is not scored** by the simulator. The planner buys generously from KLTRADE because only holding cost (0.05% a day) and expedite premium are scored. Real purchase spend is RM 784,774 to RM 839,090 per scenario and is reported separately in each result file.

## 3. What the results show (ablation)

1. **The deterministic planner does most of the work.** Using structured data only (`planner-no-msg`) cuts the five-scenario total from RM 310,615 to RM 207,802 (-33%).
2. **Reading messages helps overall, but not on every scenario.** Messages cut the total by a further RM 24,318 (`planner-live`, -12% against no-msg). They help a lot on practice1 (-RM 9,407), cancel_conflict (-RM 6,677) and burst_ecn (-RM 11,913).
3. **On two scenarios, ignoring messages scores better.**
    - practice2: no-msg RM 32,740 against live RM 35,250 (+RM 2,510).
    - malay_hostile: no-msg RM 35,315 against live RM 36,484 (+RM 1,169).
    - Cause: after ECN-041 and the Pacific Asia delay notices, the purchasing rule buys IC-WIFI2 and IC-WIFI bridge expedites. They finish more orders (practice2: 60/62 against 50/62) but the premium is larger than the penalty saved within the 25 days. Several of the orders no-msg leaves open are due late in the run, so they cost little in penalty. The message reading is correct. The expedite sizing rule (Section 7) is what overspends.
4. **The live LLM costs more than the keyword rules on one scenario.** cancel_conflict: live RM 35,605 against keyword RM 32,968 (+RM 2,637).
    - Cause: the keyword rules miss a real message, "Pacific Asia: port backlog adds another +2 working days for shipments arriving Day 8-15". The LLM extracts it correctly every time. The extra delay triggers a 1,500-unit IC-WIFI2 expedite (RM 11,625) that saves less in penalties than it costs.
    - So the keyword run scores better by being blind to a real delay. The LLM is not misreading. This is the same expedite issue as point 3.
5. **On messages they were not tuned on, the keyword rules break down and the LLM does not** (Section 4). The keyword scores on the practice-style scenarios above flatter the fallback. It should be treated as an outage safety net, not an alternative to the LLM.

## 4. Extraction accuracy (`eval/extraction_eval.py`)

Two fixture sets. Each run is saved to `eval/results/extraction_<set>_<mode>_<timestamp>.json` with every message's extracted facts.
- `messages.jsonl` (33 messages): the 23 practice messages plus 10 synthetic cases. **The prompt was refined on this set**, so its scores are training scores.
- `heldout_messages.jsonl` (21 messages): written after prompt tuning and never used to change the prompt or rules. New wording, Malay messages, ECNs on other products, order changes, a quality hold, a yield drop, a noise message and 3 new injection attempts. It also checks breakdown duration (`loss_days`), which the first set does not.

| Set | Extractor | Fact types | Fields | Injections blocked | False action facts on noise | Result file |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| messages.jsonl (tuned) | live gpt-6-luna | 100% (28/28) | 100% (109/109) | 6/6 | 0 | `extraction_messages_live_20261209T070810Z.json` |
| heldout (unseen) | live gpt-6-luna | 100% (17/17) | **97.0% (64/66)** | 3/3 | 0 | `extraction_heldout_messages_live_20261209T070905Z.json` |
| heldout (unseen) | keyword rules | 29.4% (5/17) | **27.3% (18/66)** | 0/3 flagged, 3/3 no action | 0 | `extraction_heldout_messages_fallback_20261209T064346Z.json` |

- **Live LLM error on held-out data:** HO-06, "Test station S5 is back to normal, the fault reported yesterday is fixed", lost its station and `already_fixed` fields. It is left unfixed on purpose, because fixing it would mean tuning on the held-out set.
- **Keyword rules on held-out data:** they found nothing in 11 of 17 messages, including both supplier delays, both new orders, both ECN-050 cases, the quality hold and the yield drop. They did not flag the 3 new injection attempts, but produced no action from them either.
- **Hallucination guard:** every fact's evidence must be a substring of the message, compared ignoring whitespace, case, quote and dash style and trailing punctuation. In 1 of 182 live calls in the final two runs the evidence quote did not match (practice2 run 1, message M0012). Those facts are now rescued by the keyword rules as `pending` instead of being lost (`test_all_llm_facts_rejected_falls_back_to_keywords_as_pending`).

## 5. Replan timing (`eval/load_timing_eval.py`)
- **Target (R5):** at most 5 s at p95 for an event to reach a new draft in the planner view, with three concurrent clients.
- **12 Dec, 10 warm replans:** p50 262 ms, p95 and max 388 ms, measured from the replan request through publication of the worker snapshot. Extraction was cached or unnecessary.
- **Stage p95 (ms):** fetch 22, world 0.18, project 59, purchase 54, schedule 102, validate 1.26, dry run 33.
- **Five-event burst in auto mode:** 566 ms from injection through the rendered Changes response containing all five messages, using the local mock extractor. Each of the three SSE subscribers received 13 draft updates during the trial. [Timing evidence](../eval/results/load_timing_summary.json).
- **Previously measured cold live extraction:** around 2.9 s per new message, cached by `(text_hash, prompt_version, model)`. The updated cold provider burst and browser paint times remain unmeasured.

## 6. Reliability
- The current suite passed 31 tests, including pre-commit freshness, preview correction, the tomorrow views, controls-off sign-in and commit, and the auto-cutoff fallback.
- Auto mode, practice2, `DAY_SECONDS=2`: RM 35,250.31, no missed submissions, 0 invalid runs.
- Two approvers submitting at once: exactly one submission (`UNIQUE(run_id, day)`, test `test_concurrent_double_submit_produces_single_submission`).
- Live runs are repeatable. Before the fix in Section 7.3, the same scenario gave RM 35,605 or RM 41,182 from one run to the next.

## 7. Error analysis and fixes
1. **Expedite rule ignored orders already short (fixed).** The expedite value estimate only counted orders whose material need fell on Day today+2 or later. Orders starving today were invisible. Counting them from today cut custom_malay_hostile from RM 46,993 to RM 36,484 (`test_expedite_credits_order_starved_before_bridge_start`).
2. **Expedite sizing is still the main weakness (open).** The rule prices one lot covering the whole shortage and compares it with penalty days inside the bridge window only. It is all or nothing, and it ignores the knock-on backlog. Points 3 and 4 in Section 3 both come from this. Next step: project the plan forward with and without each candidate lot, with material limits on, and buy only lots whose projected penalty saving beats their premium.
3. **Live runs were not repeatable (fixed).** The LLM sometimes left `loss_range_days` empty for "Technician thinks about 2 days". That field decides whether half a day of S2 capacity is held in reserve, so cost swung by RM 5,577 between identical runs. Code now sets the range from hedge words ("about", "thinks", "maybe", "dijangka"...) whenever the LLM leaves it empty (`test_approximate_breakdown_gets_risk_range_even_if_llm_omits_it`).
4. **A rush order could vanish (fixed).** When the LLM's evidence quote did not match the message, the whole fact was dropped. Rescued facts now come from the keyword rules as `pending`.
5. **Top cost days, planner-live:** practice1 Day 12 (IC-WIFI2 1,000-unit expedite, RM 7,750) and Day 9 (500 units, RM 3,875). practice2 Day 1 (DISPLAY and IC-WIFI bridges, RM 16,500), which cut late penalties from RM 62,250 to RM 8,150.

## 8. Limitations
1. The expedite rule (Section 7.2) is a single-day heuristic. It overspends on two of the five scenarios.
2. The scheduler is a greedy daily heuristic (ranked by penalty and slack, with setup grouping), not a multi-day optimiser.
3. Five scenarios is a small test bed. Three of them are variants of practice files written by the same team, so tuning gains may not carry over to the unseen live scenario.
4. Only one LLM (`gpt-6-luna`) was measured with saved results. Gemini support exists in `llm_client.py` but has no saved evaluation.
