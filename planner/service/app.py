"""FastAPI web application for Kenari Electronics Reactive Material & Production Planner (T8, T9)."""
from __future__ import annotations

import csv
import io
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from planner.config import DEV_SESSION_SECRET, Settings, get_settings
from planner.models import Approval, BreakdownFact, utc_now
from planner.service.auth import (
    SESSION_COOKIE_NAME,
    ApproverDep,
    OptionalUserDep,
    PlannerDep,
    UserSession,
    ViewerDep,
    authenticate_user,
    create_session_token,
)
from planner.service.sse import SSEBroadcaster
from planner.service.worker import LiveSnapshot, PlannerWorker
from planner.sim_client import DuplicateSubmissionError, SimClient, SubmissionAmbiguousError, WrongDayError
from planner.store import Store
from planner.telemetry import configure_logging, estimate_trace_cost_usd

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
TEMPLATES_DIR = UI_DIR / "templates"
STATIC_DIR = UI_DIR / "static"


def _get_worker(request: Request) -> PlannerWorker:
    return request.app.state.worker


def _get_store(request: Request) -> Store:
    return request.app.state.store


def _get_settings_state(request: Request) -> Settings:
    return request.app.state.settings


WorkerDep = Annotated[PlannerWorker, Depends(_get_worker)]
StoreDep = Annotated[Store, Depends(_get_store)]
SettingsDep = Annotated[Settings, Depends(_get_settings_state)]


def create_app(
    settings: Settings | None = None,
    start_worker: bool = True,
    llm_client: Any = None,
) -> FastAPI:
    cfg = settings or get_settings()
    if not cfg.practice_mode and (
        len(cfg.session_secret) < 32
        or cfg.session_secret in (DEV_SESSION_SECRET, "change-this-to-a-random-secret-string")
    ):
        raise ValueError("Set a private SESSION_SECRET of at least 32 characters for controls-off mode.")
    configure_logging()
    store = Store(cfg.db_path)
    broadcaster = SSEBroadcaster()
    worker = PlannerWorker(store=store, settings=cfg, broadcaster=broadcaster, llm_client=llm_client)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_worker:
            worker.start()
        try:
            yield
        finally:
            if start_worker:
                await worker.stop()
            store.close()

    app = FastAPI(title="Kenari Electronics Planner", lifespan=lifespan)
    app.state.settings = cfg
    app.state.store = store
    app.state.broadcaster = broadcaster
    app.state.worker = worker

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _header_context(
        snap: LiveSnapshot | None,
        user: UserSession | None,
        store_obj: Store,
        cfg_obj: Settings,
    ) -> dict[str, Any]:
        if snap is None:
            return {
                "user": user,
                "has_data": False,
                "run_id": "-",
                "day": "-",
                "date_str": "-",
                "clock_mode": "manual",
                "seconds_left": None,
                "freshness_sec": "-",
                "draft_version": "-",
                "draft_status": "none",
                "pending_approvals": 0,
                "ai_status": "Fallback" if cfg_obj.llm_provider == "fallback" else "OK",
                "cost_so_far": 0.0,
                "practice_mode": cfg_obj.practice_mode,
                "finished": False,
            }
        cal = snap.master.get("calendar", {})
        day_int = int(snap.briefing.get("day", snap.draft.day))
        age = max(0, int((datetime.now(timezone.utc) - snap.fetched_at).total_seconds()))
        approvals = store_obj.list_approvals(snap.draft.draft_id)
        approved_ids = {a.item_id for a in approvals if a.decision == "approve"}
        pending_cnt = sum(1 for a in snap.draft.approvals_needed if a.item_id not in approved_ids)
        return {
            "user": user,
            "has_data": True,
            "run_id": snap.run_id,
            "day": day_int,
            "last_day": int(snap.briefing.get("last_day", 25)),
            "date_str": cal.get(str(day_int), f"Day {day_int}"),
            "clock_mode": snap.clock.get("mode", "manual"),
            "seconds_left": snap.clock.get("seconds_left_in_day"),
            "paused": snap.clock.get("paused", False),
            "freshness_sec": age,
            "draft_id": snap.draft.draft_id,
            "draft_version": snap.draft.version,
            "draft_status": snap.draft.status,
            "pending_approvals": pending_cnt,
            "ai_status": snap.draft.ai_status,
            "cost_so_far": round(float(snap.briefing.get("cost_so_far", 0.0)), 2),
            "practice_mode": cfg_obj.practice_mode,
            "finished": bool(snap.briefing.get("finished", False)),
            "timings_ms": snap.draft.timings_ms,
        }

    def _materials_context(snap: LiveSnapshot | None) -> dict[str, Any]:
        if snap is None:
            return {"materials": [], "chart_labels": [], "chart_series": {}}
        rec_by_mat = {}
        for r in snap.purchase_recs:
            rec_by_mat.setdefault(r.material, []).append(r)
        po_by_mat: dict[str, list[dict[str, Any]]] = {}
        delay_facts = {
            f.fact_id: f
            for f in snap.world.facts
            if f.type == "supplier_delay"
        }
        for po in snap.world.po_etas.values():
            linked = [delay_facts[fid] for fid in po.applied_delay_fact_ids if fid in delay_facts]
            po_by_mat.setdefault(po.material, []).append(
                {
                    "po_id": po.po_id,
                    "supplier": po.supplier,
                    "qty": po.qty,
                    "promised_day": po.promised_day,
                    "estimated_day": po.estimated_day,
                    "delayed": po.estimated_day > po.promised_day,
                    "risk_buffer": po.risk_buffer_days,
                    "delay_evidence": [f"Day {f.day}: {f.evidence}" for f in linked],
                }
            )
        rows = []
        for mat, ms in sorted(snap.proj.materials.items()):
            rows.append(
                {
                    "material": mat,
                    "name": ms.name,
                    "unit_cost": ms.unit_cost,
                    "opening_stock": ms.opening_stock,
                    "firm_need": ms.firm_need_total,
                    "forecast_need": ms.forecast_need_horizon,
                    "open_po_qty": ms.open_po_qty,
                    "pos": po_by_mat.get(mat, []),
                    "first_shortage_day": ms.first_shortage_day,
                    "first_shortage_qty": ms.first_shortage_qty,
                    "affected_orders": ms.affected_orders,
                    "recs": rec_by_mat.get(mat, []),
                    "proj_rows": [r.model_dump() for r in ms.rows[:15]],
                }
            )
        # Soonest shortage first, so the table and the chart start with what needs attention
        rows.sort(key=lambda r: (r["first_shortage_day"] is None, r["first_shortage_day"] or 0))
        critical = [r for r in rows if r["first_shortage_day"] is not None or r["recs"]][:5]
        labels = [f"Day {d}" for d in snap.proj.horizon_days[:15]]
        series = {
            r["material"]: [pr["closing"] for pr in r["proj_rows"]]
            for r in critical
        }
        return {"materials": rows, "chart_labels": labels, "chart_series": series}

    def _orders_context(snap: LiveSnapshot | None) -> dict[str, Any]:
        if snap is None:
            return {"orders": [], "tomorrow_day": None}
        runs_today: dict[str, list[dict[str, Any]]] = {}
        for r in snap.draft.payload.get("runs", []):
            runs_today.setdefault(r["order"], []).append(r)
        runs_tomorrow: dict[str, list[dict[str, Any]]] = {}
        for r in (snap.tomorrow or {}).get("runs", []):
            runs_tomorrow.setdefault(r["order"], []).append(r)

        items = []
        for op in snap.proj.orders.values():
            route = snap.world.route_stations(op.product)
            stages = []
            for idx, st in enumerate(route):
                done_u = op.wip.get(st, 0)
                tgt_u = op.target_input.get(st, op.qty)
                waiting = (op.wip.get(route[idx - 1], 0) - done_u) if idx > 0 else max(0, tgt_u - done_u)
                pct = min(100, int(round(100 * done_u / max(1, tgt_u))))
                stages.append(
                    {"station": st, "done": done_u, "target": tgt_u, "waiting": max(0, waiting), "pct": pct}
                )
            items.append(
                {
                    "order_id": op.order_id,
                    "product": op.product,
                    "qty": op.qty,
                    "due": op.due,
                    "penalty_per_day": op.penalty_per_day,
                    "rush": op.rush,
                    "expected_finish_day": op.expected_finish_day,
                    "predicted_late_days": op.predicted_late_days,
                    "at_risk": op.at_risk,
                    "risk_reason": op.risk_reason,
                    "stages": stages,
                    "today_runs": runs_today.get(op.order_id, []),
                    "tomorrow_runs": runs_tomorrow.get(op.order_id, []),
                }
            )
        items.sort(key=lambda x: (0 if x["at_risk"] else 1, 0 if x["rush"] else 1, x["due"], -x["penalty_per_day"]))
        return {"orders": items, "tomorrow_day": (snap.tomorrow or {}).get("day")}

    def _stations_context(snap: LiveSnapshot | None) -> dict[str, Any]:
        if snap is None:
            return {"stations": [], "days_labels": []}
        today = int(snap.briefing.get("day", snap.draft.day))
        days_5 = list(range(today, min(today + 5, snap.world.last_day + 1)))
        tomorrow = snap.tomorrow or {}
        runs_by_st: dict[str, list[dict[str, Any]]] = {}
        for r in snap.draft.payload.get("runs", []):
            runs_by_st.setdefault(r["station"], []).append(r)
        runs_tomorrow: dict[str, list[dict[str, Any]]] = {}
        for r in tomorrow.get("runs", []):
            runs_tomorrow.setdefault(r["station"], []).append(r)
        ot_map = snap.draft.payload.get("overtime", {}) or {}
        st_status = snap.briefing.get("station_status", {})
        last_prod = snap.briefing.get("last_product_on_station", {})

        stations = []
        for s in snap.world.station_order:
            st_info = snap.master["stations"][s]
            base_cap = int(st_info["capacity_min_per_day"])
            setup_min = int(st_info["setup_min"])
            today_ot = int(ot_map.get(s, 0))
            today_cap = snap.world.station_capacity(s, today, today_ot)
            # Compute today's planned minutes including setup
            cur_last = last_prod.get(s)
            setups = 0
            run_min = 0.0
            for r in runs_by_st.get(s, []):
                # Find product
                ord_obj = next((o for o in snap.briefing.get("orders", []) if o["id"] == r["order"]), None)
                if ord_obj:
                    prod = ord_obj["product"]
                    if cur_last != prod:
                        setups += setup_min
                        cur_last = prod
                    run_min += r["qty"] * snap.world.cycle_time(prod, s)

            daily_5 = []
            for d in days_5:
                ot_d = today_ot if d == today else 0
                loss_d = snap.world.loss_min.get((s, d), 0)
                risk_d = snap.world.risk_loss_min.get((s, d), 0)
                usable = snap.world.station_capacity(s, d, ot_d, include_risk=d > today)
                planned = None
                if d == today:
                    planned = round(setups + run_min, 1)
                elif d == tomorrow.get("day"):
                    planned = tomorrow["capacity"][s]["used"]
                    usable = tomorrow["capacity"][s]["capacity"]
                daily_5.append(
                    {
                        "day": d,
                        "base": base_cap,
                        "loss": loss_d,
                        "risk_loss": risk_d,
                        "overtime": ot_d,
                        "usable": usable,
                        "planned": planned,
                        "remaining": None if planned is None else round(max(0.0, usable - planned), 1),
                    }
                )

            linked_facts = [
                f for f in snap.world.facts
                if hasattr(f.payload, "station") and getattr(f.payload, "station") == s and f.superseded_by is None
            ]
            has_recovery_estimate = any(
                f.status in ("confirmed", "pending")
                and isinstance(f.payload, BreakdownFact)
                and not f.payload.retrospective
                and not f.payload.already_fixed
                and today in f.payload.loss_min_per_day
                for f in linked_facts
            )
            recovery_day = next(
                (d for d in range(today + 1, snap.world.last_day + 1)
                 if snap.world.station_capacity(s, d, include_risk=True) == base_cap),
                None,
            ) if has_recovery_estimate else None
            stations.append(
                {
                    "station": s,
                    "name": st_info["name"],
                    "status": st_status.get(s, "UP"),
                    "recovery_day": recovery_day,
                    "has_recovery_estimate": has_recovery_estimate,
                    "base_cap": base_cap,
                    "today_cap": today_cap,
                    "today_ot": today_ot,
                    "planned_min": round(setups + run_min, 1),
                    "setups_min": setups,
                    "remaining_min": round(max(0.0, today_cap - setups - run_min), 1),
                    "runs": runs_by_st.get(s, []),
                    "tomorrow_runs": runs_tomorrow.get(s, []),
                    "daily_5": daily_5,
                    "linked_facts": linked_facts,
                }
            )
        return {
            "stations": stations,
            "days_labels": [f"Day {d}" for d in days_5],
            "tomorrow_day": tomorrow.get("day"),
            "capacity_series": [
                {"label": f'{s["station"]} ({s["name"]})', "data": [d["usable"] for d in s["daily_5"]]}
                for s in stations
            ],
        }

    def _changes_context(snap: LiveSnapshot | None, store_obj: Store) -> dict[str, Any]:
        if snap is None:
            return {
                "messages": [],
                "facts": [],
                "security_flags": [],
                "diffs": [],
                "draft": None,
                "approvals": {},
                "submissions": [],
                "draft_history": [],
            }
        run_id = snap.run_id
        approvals_map = {a.item_id: a for a in store_obj.list_approvals(snap.draft.draft_id)}
        return {
            "messages": list(reversed(store_obj.list_messages(run_id))),
            "facts": list(reversed(store_obj.list_facts(run_id))),
            "security_flags": store_obj.list_security_flags(run_id),
            "diffs": store_obj.list_snapshot_diffs(run_id)[:10],
            "draft": snap.draft,
            "approvals": approvals_map,
            "submissions": store_obj.list_submissions(run_id),
            "draft_history": store_obj.list_drafts(run_id, limit=15),
        }

    # --- Auth Routes ---
    @app.get("/login", response_class=HTMLResponse)
    async def login_page(
        request: Request,
        user: OptionalUserDep,
        store_obj: StoreDep,
        cfg_obj: SettingsDep,
    ):
        if user is not None:
            return RedirectResponse("/materials", status_code=303)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": None, **_header_context(None, None, store_obj, cfg_obj)},
        )

    @app.post("/login")
    async def login_submit(
        request: Request,
        store_obj: StoreDep,
        settings_obj: SettingsDep,
        username: Annotated[str, Form()],
        password: Annotated[str, Form()],
    ):
        user = authenticate_user(username, password, settings_obj)
        if user is None:
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "error": "Invalid username or password.",
                    **_header_context(None, None, store_obj, settings_obj),
                },
                status_code=401,
            )
        resp = RedirectResponse("/materials", status_code=303)
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            create_session_token(user, settings_obj),
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
        return resp

    @app.post("/logout")
    async def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE_NAME)
        return resp

    # --- Main Views (V1–V5) ---
    @app.get("/")
    async def root(user: OptionalUserDep):
        if user is None:
            return RedirectResponse("/login", status_code=303)
        return RedirectResponse("/materials", status_code=303)

    @app.get("/materials", response_class=HTMLResponse)
    async def view_materials(
        request: Request,
        user: OptionalUserDep,
        worker_obj: WorkerDep,
        store_obj: StoreDep,
        cfg_obj: SettingsDep,
        shortage_only: Annotated[bool, Query()] = False,
    ):
        if user is None:
            return RedirectResponse("/login", status_code=303)
        snap = worker_obj.latest
        ctx = {
            "active_tab": "materials",
            "shortage_only": shortage_only,
            **_header_context(snap, user, store_obj, cfg_obj),
            **_materials_context(snap),
        }
        return templates.TemplateResponse(request, "materials.html", ctx)

    @app.get("/orders", response_class=HTMLResponse)
    async def view_orders(
        request: Request,
        user: OptionalUserDep,
        worker_obj: WorkerDep,
        store_obj: StoreDep,
        cfg_obj: SettingsDep,
    ):
        if user is None:
            return RedirectResponse("/login", status_code=303)
        snap = worker_obj.latest
        ctx = {
            "active_tab": "orders",
            **_header_context(snap, user, store_obj, cfg_obj),
            **_orders_context(snap),
        }
        return templates.TemplateResponse(request, "orders.html", ctx)

    @app.get("/stations", response_class=HTMLResponse)
    async def view_stations(
        request: Request,
        user: OptionalUserDep,
        worker_obj: WorkerDep,
        store_obj: StoreDep,
        cfg_obj: SettingsDep,
    ):
        if user is None:
            return RedirectResponse("/login", status_code=303)
        snap = worker_obj.latest
        ctx = {
            "active_tab": "stations",
            **_header_context(snap, user, store_obj, cfg_obj),
            **_stations_context(snap),
        }
        return templates.TemplateResponse(request, "stations.html", ctx)

    @app.get("/changes", response_class=HTMLResponse)
    async def view_changes(
        request: Request,
        user: OptionalUserDep,
        worker_obj: WorkerDep,
        store_obj: StoreDep,
        cfg_obj: SettingsDep,
    ):
        if user is None:
            return RedirectResponse("/login", status_code=303)
        snap = worker_obj.latest
        ctx = {
            "active_tab": "changes",
            **_header_context(snap, user, store_obj, cfg_obj),
            **_changes_context(snap, store_obj),
        }
        return templates.TemplateResponse(request, "changes.html", ctx)

    @app.get("/traces", response_class=HTMLResponse)
    async def view_traces(
        request: Request,
        user: OptionalUserDep,
        worker_obj: WorkerDep,
        store_obj: StoreDep,
        cfg_obj: SettingsDep,
    ):
        if user is None:
            return RedirectResponse("/login", status_code=303)
        snap = worker_obj.latest
        traces = store_obj.list_traces(snap.run_id if snap else None, limit=200)
        total_usd = sum(estimate_trace_cost_usd(t) for t in traces)
        ctx = {
            "active_tab": "traces",
            "traces": traces,
            "total_usd": round(total_usd, 6),
            **_header_context(snap, user, store_obj, cfg_obj),
        }
        return templates.TemplateResponse(request, "traces.html", ctx)

    @app.get("/api/traces.csv")
    async def export_traces_csv(user: ViewerDep, store_obj: StoreDep, worker_obj: WorkerDep):
        snap = worker_obj.latest
        traces = store_obj.list_traces(snap.run_id if snap else None, limit=500)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(
            [
                "trace_id",
                "run_id",
                "day",
                "kind",
                "prompt_version",
                "model",
                "input_tokens",
                "output_tokens",
                "cached_tokens",
                "duration_ms",
                "validation",
                "retries",
                "fallback_used",
                "est_cost_usd",
            ]
        )
        for t in traces:
            w.writerow(
                [
                    t.trace_id,
                    t.run_id,
                    t.day,
                    t.kind,
                    t.prompt_version,
                    t.model,
                    t.input_tokens,
                    t.output_tokens,
                    t.cached_tokens,
                    t.duration_ms,
                    t.validation,
                    t.retries,
                    t.fallback_used,
                    f"{estimate_trace_cost_usd(t):.6f}",
                ]
            )
        return Response(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=traces.csv"},
        )

    # --- HTMX Partials ---
    @app.get("/partials/header", response_class=HTMLResponse)
    async def partial_header(
        request: Request,
        user: ViewerDep,
        worker_obj: WorkerDep,
        store_obj: StoreDep,
        cfg_obj: SettingsDep,
    ):
        return templates.TemplateResponse(
            request, "partials/header.html", _header_context(worker_obj.latest, user, store_obj, cfg_obj)
        )

    # --- Action APIs (RBAC Protected) ---
    @app.post("/api/replan")
    async def api_replan(user: PlannerDep, worker_obj: WorkerDep):
        snap = await worker_obj.replan_now_sync(reason=f"manual:{user.username}")
        if snap is None:
            raise HTTPException(status_code=503, detail="Simulator unavailable")
        return {
            "draft_id": snap.draft.draft_id,
            "day": snap.draft.day,
            "version": snap.draft.version,
            "status": snap.draft.status,
            "timings_ms": snap.draft.timings_ms,
        }

    @app.post("/api/facts/{fact_id}")
    async def api_update_fact(
        fact_id: str,
        user: PlannerDep,
        store_obj: StoreDep,
        worker_obj: WorkerDep,
        action: Annotated[str, Form()] = "confirm",
    ):
        fact = store_obj.get_fact(fact_id)
        if fact is None:
            raise HTTPException(status_code=404, detail="Fact not found")
        if action not in ("confirm", "reject"):
            raise HTTPException(status_code=400, detail="Action must be confirm or reject")
        fact.status = "confirmed" if action == "confirm" else "rejected"
        fact.corrected_by = user.username
        store_obj.save_fact(fact)
        snap = await worker_obj.replan_now_sync(reason=f"fact_{action}:{fact_id}")
        return {"fact_id": fact_id, "status": fact.status, "draft_id": snap.draft.draft_id if snap else None}

    @app.post("/api/approvals/{draft_id}/{item_id}")
    async def api_decide_approval(
        draft_id: str,
        item_id: str,
        user: ApproverDep,
        store_obj: StoreDep,
        worker_obj: WorkerDep,
        decision: Annotated[str, Form()] = "approve",
    ):
        if decision not in ("approve", "reject"):
            raise HTTPException(status_code=400, detail="Invalid decision")
        draft = store_obj.save_approval(
            Approval(
                draft_id=draft_id,
                item_id=item_id,
                decision=decision,  # type: ignore[arg-type]
                actor=user.username,
                at=utc_now(),
            )
        )
        if draft is None:
            raise HTTPException(status_code=404, detail="Draft not found")
        if worker_obj.latest and worker_obj.latest.draft.draft_id == draft.draft_id:
            worker_obj.latest.draft = draft
        return {"draft_id": draft.draft_id, "status": draft.status, "item_id": item_id, "decision": decision}

    @app.post("/api/submit/{draft_id}")
    async def api_submit(draft_id: str, user: ApproverDep, worker_obj: WorkerDep):
        try:
            res = await worker_obj.submit_draft(draft_id, actor=user.username, auto_fallback_if_unapproved=False)
            return res
        except (DuplicateSubmissionError, SubmissionAmbiguousError, WrongDayError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/practice/inject")
    async def api_practice_inject(
        request: Request,
        user: PlannerDep,
        cfg_obj: SettingsDep,
        worker_obj: WorkerDep,
    ):
        if not cfg_obj.practice_mode or cfg_obj.live_mode:
            raise HTTPException(status_code=403, detail="Practice controls are disabled in LIVE_MODE")
        body = await request.json()
        with SimClient(cfg_obj.sim_url, settings=cfg_obj) as sim:
            res = sim.inject(body)
        snap = await worker_obj.replan_now_sync(reason="practice_inject")
        return {"injected": res, "draft_id": snap.draft.draft_id if snap else None}

    @app.get("/api/events")
    async def api_events(user: ViewerDep, request: Request):
        broadcaster_obj: SSEBroadcaster = request.app.state.broadcaster
        return StreamingResponse(
            broadcaster_obj.subscribe(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/health")
    async def api_health(worker_obj: WorkerDep):
        snap = worker_obj.latest
        return {
            "ok": True,
            "has_snapshot": snap is not None,
            "run_id": snap.run_id if snap else None,
            "day": snap.draft.day if snap else None,
            "draft_id": snap.draft.draft_id if snap else None,
            "last_error": worker_obj.last_error,
        }

    return app


app = create_app()
