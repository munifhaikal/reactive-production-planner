"""End-to-end daily planning loop orchestrator (Steps 1–15, §12)."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

from planner.config import Settings, get_settings
from planner.events.ingest import IngestResult, ingest_briefing
from planner.models import Fact, PlanDraft, Submission
from planner.planning.explain import build_reasons, compute_draft_diff, flag_approvals
from planner.planning.fallback import build_fallback_plan
from planner.planning.projection import ProjectionResult, project_world
from planner.planning.purchasing import PurchaseRecommendation, choose_purchases
from planner.planning.scheduler import ScheduleResult, schedule_today
from planner.planning.validator import (
    limited_runs,
    simulate_day_local,
    trim_runs_to_execution,
    validate_plan,
)
from planner.sim_client import SimClient
from planner.state.history import HistoryProfiles, load_history_profiles
from planner.state.world import WorldState
from planner.store import Store
from planner.telemetry import StageTimer

logger = logging.getLogger("kenari.engine")


def compute_input_revision(briefing_hash: str, facts: list[Fact]) -> str:
    active_sig = [
        (f.fact_id, f.status, f.superseded_by, f.corrected_by, f.payload.model_dump(mode="json"))
        for f in facts
    ]
    raw = json.dumps({"b": briefing_hash, "f": active_sig}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def preview_next_day(world: WorldState, plan: dict[str, Any]) -> dict[str, Any] | None:
    """Preview tomorrow's work assuming today's draft executes and no new orders arrive."""
    day = world.day + 1
    if day > world.last_day:
        return None
    execution = simulate_day_local(world, plan)
    orders = [
        {**order, "wip": execution["end_orders"][order["id"]]["done"]}
        for order in world.briefing["orders"]
        if execution["end_orders"][order["id"]]["status"] == "OPEN"
    ]
    purchase_orders = [
        po for po in world.briefing["purchase_orders"]
        if world.po_etas[po["id"]].estimated_day >= day
    ]
    purchase_orders.extend(
        {
            **purchase,
            "id": f"projected-{index}",
            "ordered_day": world.day,
            "promised_arrival": purchase["arrival_day"],
        }
        for index, purchase in enumerate(execution["purchases"], start=1)
    )
    briefing = {
        **world.briefing,
        "day": day,
        "orders": orders,
        "stock": execution["end_stock"],
        "purchase_orders": purchase_orders,
        "last_product_on_station": execution["end_last_product"],
        "station_status": {},
        "inbox": [],
    }
    forecast = WorldState(world.run_id, day, world.last_day, world.master, briefing, world.history, world.facts)
    # Allow for a tentative repair slipping into tomorrow.
    for station in forecast.station_order:
        key = (station, day)
        forecast.loss_min[key] = max(forecast.loss_min.get(key, 0), forecast.risk_loss_min.get(key, 0))
    schedule = schedule_today(forecast, project_world(forecast), allow_overtime=False)
    return {
        "day": day,
        "runs": schedule.runs,
        "capacity": simulate_day_local(forecast, {"runs": schedule.runs})["capacity_used"],
    }


def build_draft_for_ingest(
    store: Store,
    sim: SimClient,
    ingest: IngestResult,
    settings: Settings,
    history: HistoryProfiles,
    use_messages: bool = True,
    force_fallback: bool = False,
    extractor: Any = None,
    triggers: list[str] | None = None,
    run_dry_preview: bool = True,
) -> tuple[PlanDraft, WorldState, ProjectionResult, list[PurchaseRecommendation]]:
    """Run Steps 4–12 of the daily planning loop and persist the resulting PlanDraft."""
    timer = StageTimer()
    run_id = ingest.run_id
    briefing = ingest.briefing
    day = int(briefing["day"])
    last_day = int(briefing["last_day"])
    ai_status: str = "OK"

    # Step 4: Extract facts from new messages (if enabled)
    with timer.stage("extract"):
        if not use_messages:
            ai_status = "Fallback"
        elif extractor is not None and ingest.new_messages:
            ext_res = extractor.extract_batch(
                run_id=run_id,
                day=day,
                messages=ingest.new_messages,
                master=ingest.master,
                briefing=briefing,
                snapshot_diff=ingest.snapshot_diff,
            )
            if ext_res.fallback_used:
                ai_status = "Fallback"
            elif ext_res.degraded:
                ai_status = "Degraded"
        elif settings.llm_provider == "fallback":
            ai_status = "Fallback"

    facts = store.list_facts(run_id) if use_messages else []
    input_rev = compute_input_revision(ingest.briefing_hash, facts)

    # Step 5: Build WorldState
    with timer.stage("world"):
        world = WorldState(
            run_id=run_id,
            day=day,
            last_day=last_day,
            master=ingest.master,
            briefing=briefing,
            history=history,
            facts=facts,
        )

    # Step 6–8: Projection, Purchasing, Scheduling (with fallback protection)
    fallback_triggered = force_fallback
    purchase_recs: list[PurchaseRecommendation] = []
    sched = ScheduleResult(runs=[], overtime={}, overtime_rationale={})

    if not fallback_triggered:
        try:
            with timer.stage("project"):
                proj = project_world(world)
            with timer.stage("purchase"):
                purchases, purchase_recs = choose_purchases(world, proj, allow_expedite=True)
            with timer.stage("schedule"):
                sched = schedule_today(world, proj, allow_overtime=True)
            raw_plan = {
                "day": day,
                "runs": sched.runs,
                "overtime": sched.overtime,
                "purchases": purchases,
            }
        except Exception as exc:
            logger.exception("Full planner failed on day %s, using fallback: %s", day, exc)
            fallback_triggered = True
            ai_status = "Fallback"

    if fallback_triggered:
        with timer.stage("project"):
            proj = project_world(world)
        with timer.stage("schedule"):
            raw_plan = build_fallback_plan(world)

    # Step 10: Validate
    with timer.stage("validate"):
        val = validate_plan(world, raw_plan, settings=settings)
        plan = val.sanitized_plan
        if not val.is_valid:
            if limited_runs(val.predicted_sim):
                plan = trim_runs_to_execution(world, plan, val.predicted_sim)
            val = validate_plan(world, plan, settings=settings)
        if not val.is_valid:
            logger.warning("Plan validation issues on Day %s; using fallback: %s", day, val.errors)
            val = validate_plan(world, build_fallback_plan(world), settings=settings)
            if not val.is_valid:
                safe = {"day": day, "runs": [], "overtime": {}, "purchases": []}
                val = validate_plan(world, safe, settings=settings)
            ai_status = "Fallback"
        plan = val.sanitized_plan

    # Step 11: Reconcile the local model and the official execution preview.
    preview: dict[str, Any] | None = None
    if run_dry_preview:
        with timer.stage("dry_run"):
            preview = sim.dry_run(plan)
            for _ in range(2):
                if not limited_runs(preview):
                    break
                plan = trim_runs_to_execution(world, plan, preview)
                val = validate_plan(world, plan, settings=settings)
                if limited_runs(val.predicted_sim):
                    plan = trim_runs_to_execution(world, val.sanitized_plan, val.predicted_sim)
                    val = validate_plan(world, plan, settings=settings)
                plan = val.sanitized_plan
                preview = sim.dry_run(plan)
            if not val.is_valid or limited_runs(preview) or preview.get("warnings"):
                raise ValueError(f"No validated simulator preview for Day {day}")

    purchased = {(p["material"], p["supplier"], p["qty"], p["expedite"]) for p in plan["purchases"]}
    purchase_recs = [
        rec for rec in purchase_recs
        if (rec.material, rec.supplier, rec.qty, rec.expedite) in purchased
    ]
    sched = ScheduleResult(
        runs=plan["runs"],
        overtime=plan["overtime"],
        overtime_rationale={s: reason for s, reason in sched.overtime_rationale.items() if s in plan["overtime"]},
    )

    # Step 12: Explanations, Approvals, Diff, Save Draft
    with timer.stage("explain"):
        prev_draft = store.get_latest_draft(run_id, day=day) or store.get_latest_draft(run_id)
        pred_costs = val.predicted_sim.get("predicted_costs", {})
        pred_late_cnt = sum(1 for op in proj.orders.values() if op.at_risk)
        predicted_kpis = {
            "predicted_late_orders": pred_late_cnt,
            "predicted_day_cost_rm": round(
                pred_costs.get("late_penalty", 0.0)
                + pred_costs.get("overtime", 0.0)
                + pred_costs.get("expedite", 0.0)
                + pred_costs.get("holding", 0.0),
                2,
            ),
            "purchase_value_rm": pred_costs.get("purchase_value", 0.0),
            "projected_shortage_days": proj.projected_shortage_days,
            "validation_errors": len(val.errors),
            "validation_warnings": len(val.warnings),
        }
        trig_list = list(triggers or [])
        if ingest.new_messages:
            trig_list.append(f"{len(ingest.new_messages)} new message(s)")
        if ingest.snapshot_diff and (
            ingest.snapshot_diff.new_orders or ingest.snapshot_diff.changed_orders
        ):
            trig_list.append("order book updated")
        if not trig_list:
            trig_list.append(f"Day {day} planning")

        if (
            prev_draft is not None
            and prev_draft.diff is not None
            and prev_draft.day == day
            and prev_draft.input_revision == input_rev
            and prev_draft.payload == plan
        ):
            # Same inputs and plan (duplicate event): keep showing the last real change.
            diff = prev_draft.diff
        else:
            diff = compute_draft_diff(prev_draft, plan, predicted_kpis, trig_list)
        approvals = flag_approvals(world, proj, plan, purchase_recs, sched, facts, settings=settings)
        reasons = build_reasons(world, proj, purchase_recs, sched, facts, approvals)

        version = store.next_draft_version(run_id, day)
        draft_id = f"{run_id}-d{day}-v{version}"
        draft = PlanDraft(
            draft_id=draft_id,
            run_id=run_id,
            day=day,
            version=version,
            input_revision=input_rev,
            payload=plan,
            preview=preview,
            predicted_kpis=predicted_kpis,
            reasons=reasons,
            approvals_needed=approvals,
            diff=diff,
            timings_ms=dict(timer.timings_ms, total=timer.total_ms()),
            status="approved" if not approvals else "draft",
            ai_status=ai_status,  # type: ignore[arg-type]
        )
        store.save_draft(draft)

    return draft, world, proj, purchase_recs


def run_full_scenario(
    base_url: str,
    settings: Settings,
    use_messages: bool = True,
    force_fallback: bool = False,
    auto_mode: bool = False,
    day_seconds: float = 4.0,
    extractor: Any = None,
    extractor_factory: Any = None,
) -> dict[str, Any]:
    """Run all days of a scenario against `base_url` (used by eval/run_benchmark.py)."""
    store = Store(settings.db_path)
    if extractor is None and extractor_factory is not None:
        extractor = extractor_factory(store)
    history = load_history_profiles(settings.history_dir)
    day_logs: list[dict[str, Any]] = []
    timings_ms: list[float] = []
    total_purchase_spend = 0.0
    total_proj_shortage_days = 0
    total_val_errors = 0
    last_run_id: str | None = None

    with SimClient(base_url, settings=settings) as sim:
        master = sim.get_master()
        materials = master["materials"]

        if auto_mode and settings.practice_mode:
            sim.set_clock(mode="auto", day_seconds=day_seconds, paused=False)

        while True:
            b = sim.get_briefing()
            if b["finished"]:
                break
            ingest = ingest_briefing(store, b, lambda: master)
            last_run_id = ingest.run_id
            draft, _, proj, _ = build_draft_for_ingest(
                store=store,
                sim=sim,
                ingest=ingest,
                settings=settings,
                history=history,
                use_messages=use_messages,
                force_fallback=force_fallback,
                extractor=extractor,
                run_dry_preview=True,
            )
            total_proj_shortage_days += proj.projected_shortage_days
            total_val_errors += int(draft.predicted_kpis.get("validation_errors", 0))
            timings_ms.append(float(draft.timings_ms.get("total", 0.0)))

            payload_str = json.dumps(draft.payload, sort_keys=True)
            sub = Submission(
                run_id=ingest.run_id,
                day=b["day"],
                draft_id=draft.draft_id,
                payload_sha256=hashlib.sha256(payload_str.encode()).hexdigest(),
                status="sent",
            )
            store.acquire_submission_lock(sub)
            res = sim.submit_plan(draft.payload)
            store.update_submission(ingest.run_id, b["day"], "executed", res)

            if auto_mode:
                # Wait until simulator clock advances past b["day"]
                cur_d = b["day"]
                while True:
                    clk = sim.get_clock()
                    if clk["finished"] or int(clk["day"]) > cur_d:
                        break
                    time.sleep(0.15)
            else:
                for pu in res.get("purchases", []):
                    m_info = materials[pu["material"]]
                    opt = [
                        o for o in m_info["supplier_options"] if o["supplier"] == pu["supplier"]
                    ][0]
                    pf = 1.5 if pu["expedite"] else float(opt["price_factor"])
                    total_purchase_spend += pu["qty"] * float(m_info["unit_cost"]) * pf
                day_logs.append(res)

        report = sim.get_report()
        traces = store.list_traces()
        llm_tokens = {
            "input": sum(t.input_tokens for t in traces),
            "output": sum(t.output_tokens for t in traces),
            "cached": sum(t.cached_tokens for t in traces),
        }
        hal_rej = 0
        for t in traces:
            if "_rejected_" in t.validation:
                try:
                    hal_rej += int(t.validation.rsplit("_rejected_", 1)[1])
                except ValueError:
                    pass
        models_used = sorted({t.model for t in traces if t.model})
        # Persist every extracted fact so runs can be compared message by message (eval evidence)
        facts_dump = [
            {
                "day": f.day,
                "msg_id": f.source_msg_id,
                "type": f.type,
                "status": f.status,
                "confidence": f.confidence,
                "evidence": f.evidence,
                "superseded_by": f.superseded_by,
                "payload": f.payload.model_dump(mode="json"),
            }
            for f in (store.list_facts(last_run_id) if last_run_id else [])
        ]

    store.close()
    return {
        "report": report,
        "day_logs": day_logs,
        "purchase_spend_rm": round(total_purchase_spend, 2),
        "projected_shortage_days": total_proj_shortage_days,
        "timings_ms": timings_ms,
        "validation_errors": total_val_errors,
        "invalid_runs": sum(
            1 for d in day_logs for r in d.get("runs", []) if r.get("limited_by") == "invalid"
        ),
        "llm_model": models_used[0] if models_used else settings.llm_provider,
        "llm_calls": len(traces),
        "llm_cache_hits": sum(1 for t in traces if t.validation == "cache_hit"),
        "llm_fallbacks": sum(1 for t in traces if t.fallback_used),
        "llm_retries": sum(t.retries for t in traces),
        "hallucinations_rejected": hal_rej,
        "llm_duration_ms_total": round(sum(t.duration_ms for t in traces), 2),
        "llm_tokens": llm_tokens,
        "facts": facts_dump,
    }
