"""Multi-day material & stage projection engine (T4, R2)."""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from planner.models import MaterialProjectionRow
from planner.state.world import WorldState


@dataclass
class OrderProjection:
    order_id: str
    product: str
    qty: int
    due: int
    penalty_per_day: float
    rush: bool
    wip: dict[str, int]
    target_input: dict[str, int]
    expected_finish_day: int | None
    predicted_late_days: int
    at_risk: bool
    risk_reason: str | None
    stage_days: dict[str, list[int]] = field(default_factory=dict)


@dataclass
class MaterialSummary:
    material: str
    name: str
    unit_cost: float
    opening_stock: float
    firm_need_total: float
    forecast_need_horizon: float
    open_po_qty: int
    first_shortage_day: int | None
    first_shortage_qty: float
    affected_orders: list[str]
    rows: list[MaterialProjectionRow]


@dataclass
class ProjectionResult:
    horizon_days: list[int]
    orders: dict[str, OrderProjection]
    materials: dict[str, MaterialSummary]
    projected_shortage_days: int


def _order_urgency_key(
    o: dict[str, Any], world: WorldState, today: int, last_day: int
) -> tuple[Any, ...]:
    due = int(o["due"])
    after_horizon = 1 if due > last_day else 0
    pen = float(o["penalty_per_day"])
    rush = 1 if o.get("rush") else 0
    prod = o["product"]
    route = world.route_stations(prod)
    rem_min = 0.0
    target = world.target_input_per_stage(o, today)
    for st in route:
        rem_u = max(0, target[st] - int(o["wip"].get(st, 0)))
        rem_min += rem_u * world.cycle_time(prod, st)
    est_days_needed = rem_min / 360.0
    slack = due - today - est_days_needed
    # Higher priority first (sort ascending -> negate score)
    days_overdue_or_close = max(1.0, (today + est_days_needed) - due + 1.0)
    wspt = (pen * days_overdue_or_close) / max(10.0, rem_min)
    return (after_horizon, -rush if slack < 3.0 else 0, -wspt, due, -pen, o["id"])


def project_world(
    world: WorldState,
    horizon: int | None = None,
    ignore_materials_in_schedule_sim: bool = False,
) -> ProjectionResult:
    """Forward-simulate open orders across `horizon` days to project stage timing and material needs."""
    today = world.day
    h_len = horizon if horizon is not None else max(world.last_day - today + 1, 15)
    horizon_days = list(range(today, today + h_len))

    open_orders = list(world.briefing.get("orders", []))
    products = world.master["products"]
    materials = world.master["materials"]
    stations = world.master["stations"]

    # Track WIP for forward simulation
    sim_wip: dict[str, dict[str, int]] = {
        o["id"]: {k: int(v) for k, v in o.get("wip", {}).items()} for o in open_orders
    }
    sim_target: dict[str, dict[str, int]] = {
        o["id"]: world.target_input_per_stage(o, today) for o in open_orders
    }
    last_prod = dict(world.briefing.get("last_product_on_station", {}))
    finish_day: dict[str, int | None] = {o["id"]: None for o in open_orders}
    stage_days: dict[str, dict[str, list[int]]] = {
        o["id"]: defaultdict(list) for o in open_orders
    }
    firm_mat_demand: dict[tuple[str, int], float] = defaultdict(float)
    firm_mat_orders: dict[tuple[str, int], dict[str, float]] = defaultdict(lambda: defaultdict(float))

    sorted_orders = sorted(
        open_orders, key=lambda o: _order_urgency_key(o, world, today, world.last_day)
    )

    # First pass: capacity-only forward sim (to find TRUE material needs on the day stages can run)
    # Plus track which orders hit material stockouts in a separate stock tracking pass
    for d in horizon_days:
        cap = {
            s: world.station_capacity(s, d, overtime=0, include_risk=True)
            for s in world.station_order
        }
        used = {s: 0.0 for s in world.station_order}
        for s in world.station_order:
            for o in sorted_orders:
                oid = o["id"]
                if finish_day[oid] is not None:
                    continue
                prod = o["product"]
                route = world.route_stations(prod)
                if s not in route:
                    continue
                idx = route.index(s)
                if idx == 0:
                    avail = sim_target[oid][s] - sim_wip[oid][s]
                else:
                    avail = sim_wip[oid][route[idx - 1]] - sim_wip[oid][s]
                if avail <= 0:
                    continue
                ct = world.cycle_time(prod, s)
                setup = 0 if last_prod.get(s) == prod else int(stations[s]["setup_min"])
                cap_left = cap[s] - used[s]
                cap_qty = int((cap_left - setup) // ct) if cap_left > setup else 0
                if cap_qty <= 0:
                    continue
                q = min(avail, cap_qty)
                used[s] += setup + q * ct
                last_prod[s] = prod
                stage_days[oid][s].append(d)
                # Record material demand at effective BOM for day d
                for mat, per_u, bom_st in world.effective_bom(prod, d):
                    if bom_st == s:
                        qty_req = q * per_u
                        firm_mat_demand[(mat, d)] += qty_req
                        firm_mat_orders[(mat, d)][oid] += qty_req
                good = int(round(q * (1.0 - world.scrap_rate(s, prod, d))))
                sim_wip[oid][s] += good
                last_st = route[-1]
                if sim_wip[oid][last_st] >= int(o["qty"]):
                    finish_day[oid] = d

    # Forecast demand from history (never past last_day, respects effective BOM on day d)
    # New orders arriving on future days take ~1-2 days after arrival before hitting S1 behind existing backlog.
    forecast_mat_demand: dict[tuple[str, int], float] = defaultdict(float)
    for d in horizon_days:
        if d > world.last_day or d == today:
            continue
        days_ahead = d - today
        ramp = 0.25 if days_ahead == 1 else (0.6 if days_ahead == 2 else 1.0)
        for prod, prof in world.history.product_demand.items():
            if prod not in products or prof.daily_units <= 0:
                continue
            route = world.route_stations(prod)
            first_st = route[0]
            for mat, per_u, bom_st in world.effective_bom(prod, d):
                offset = 0 if bom_st == first_st else 1
                target_d = d + offset
                if target_d <= world.last_day:
                    forecast_mat_demand[(mat, target_d)] += prof.daily_units * per_u * ramp

    # Receipts & holds by (material, day)
    receipts: dict[tuple[str, int], float] = defaultdict(float)
    po_by_mat: dict[str, int] = defaultdict(int)
    for po in world.po_etas.values():
        # Arrivals <= today arrive on today
        arr_d = max(today, po.estimated_day)
        receipts[(po.material, arr_d)] += po.qty
        po_by_mat[po.material] += po.qty

    holds: dict[tuple[str, int], float] = defaultdict(float)
    for (mat, hd), hq in world.holds_by_mat_day.items():
        if hd >= today:
            holds[(mat, hd)] += hq

    # Build inventory trajectory per material
    mat_summaries: dict[str, MaterialSummary] = {}
    projected_shortage_days = 0
    initial_stock = world.briefing.get("stock", {})

    for mat, m_info in sorted(materials.items()):
        opening = float(initial_stock.get(mat, 0.0))
        rows: list[MaterialProjectionRow] = []
        first_short_day: int | None = None
        first_short_qty = 0.0
        affected_set: set[str] = set()
        firm_total = 0.0
        fcst_total = 0.0

        cur_open = opening
        for d in horizon_days:
            rec = receipts.get((mat, d), 0.0)
            h_raw = holds.get((mat, d), 0.0)
            h_eff = min(h_raw, max(0.0, cur_open + rec))
            f_dem = round(firm_mat_demand.get((mat, d), 0.0), 3)
            fc_dem = round(forecast_mat_demand.get((mat, d), 0.0), 3)
            firm_total += f_dem
            fcst_total += fc_dem
            closing = round(cur_open + rec - h_eff - f_dem - fc_dem, 3)

            # Check firm-only shortage too (for affected order attribution)
            closing_firm_only = cur_open + rec - h_eff - f_dem
            if closing_firm_only < -1e-6:
                projected_shortage_days += 1
                if first_short_day is None:
                    first_short_day = d
                    first_short_qty = round(-closing_firm_only, 2)
                for oid in firm_mat_orders.get((mat, d), {}):
                    affected_set.add(oid)
            elif closing < -1e-6 and first_short_day is None:
                first_short_day = d
                first_short_qty = round(-closing, 2)

            rows.append(
                MaterialProjectionRow(
                    material=mat,
                    day=d,
                    opening=round(cur_open, 2),
                    receipts=round(rec, 2),
                    holds=round(h_eff, 2),
                    firm_demand=f_dem,
                    forecast_demand=fc_dem,
                    closing=closing,
                    demand_by_order=dict(firm_mat_orders.get((mat, d), {})),
                )
            )
            cur_open = closing

        mat_summaries[mat] = MaterialSummary(
            material=mat,
            name=m_info["name"],
            unit_cost=float(m_info["unit_cost"]),
            opening_stock=round(opening, 2),
            firm_need_total=round(firm_total, 2),
            forecast_need_horizon=round(fcst_total, 2),
            open_po_qty=po_by_mat.get(mat, 0),
            first_shortage_day=first_short_day,
            first_shortage_qty=first_short_qty,
            affected_orders=sorted(affected_set),
            rows=rows,
        )

    # Order risk summaries
    order_projections: dict[str, OrderProjection] = {}
    for o in open_orders:
        oid = o["id"]
        due = int(o["due"])
        fday = finish_day[oid]
        late_days = max(0, (fday if fday is not None else today + h_len) - due)
        at_risk = (fday is None) or (fday > due)
        reasons: list[str] = []
        # Check if any material needed by this order has a shortage before due
        for mat, ms in mat_summaries.items():
            if oid in ms.affected_orders:
                reasons.append(f"material shortage ({mat} Day {ms.first_shortage_day})")
        # Check if any station on route has breakdown/capacity bottleneck
        for st in world.route_stations(o["product"]):
            if world.is_confirmed_down(st, today):
                reasons.append(f"{st} DOWN today")
            elif world.loss_min.get((st, today), 0) > 0:
                reasons.append(f"{st} degraded")
        if at_risk and not reasons:
            reasons.append("capacity / bottleneck queue")

        order_projections[oid] = OrderProjection(
            order_id=oid,
            product=o["product"],
            qty=int(o["qty"]),
            due=due,
            penalty_per_day=float(o["penalty_per_day"]),
            rush=bool(o.get("rush", False)),
            wip={k: int(v) for k, v in o.get("wip", {}).items()},
            target_input=sim_target[oid],
            expected_finish_day=fday,
            predicted_late_days=late_days,
            at_risk=at_risk,
            risk_reason="; ".join(dict.fromkeys(reasons)) if reasons else None,
            stage_days=dict(stage_days[oid]),
        )

    return ProjectionResult(
        horizon_days=horizon_days,
        orders=order_projections,
        materials=mat_summaries,
        projected_shortage_days=projected_shortage_days,
    )
