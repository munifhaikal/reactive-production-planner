"""Production scheduler with same-day WIP flow, ECN pre-build awareness, and targeted overtime (T6, R3)."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from planner.planning.projection import ProjectionResult
from planner.state.world import WorldState


@dataclass
class ScheduleResult:
    runs: list[dict[str, Any]]
    overtime: dict[str, int]
    overtime_rationale: dict[str, str]


def _order_priority_score(
    o: dict[str, Any],
    world: WorldState,
    proj: ProjectionResult,
    today: int,
) -> tuple[Any, ...]:
    """Compute urgency tuple (smaller = scheduled earlier)."""
    oid = o["id"]
    due = int(o["due"])
    pen = float(o["penalty_per_day"])
    rush = 1 if o.get("rush") else 0
    prod = o["product"]
    route = world.route_stations(prod)
    target = world.target_input_per_stage(o, today)

    rem_work = 0.0
    for st in route:
        rem_u = max(0, target[st] - int(o["wip"].get(st, 0)))
        rem_work += rem_u * world.cycle_time(prod, st)

    # Orders due AFTER last_day never pay late penalty in the 25-day run
    after_horizon = 1 if due > world.last_day else 0

    op = proj.orders.get(oid)
    pred_late = op.predicted_late_days if op else max(0, today - due + 1)
    # Also boost orders due very soon or already overdue
    urgency_days = max(1.0, float(pred_late) if pred_late > 0 else max(0.5, 4.0 - max(0, due - today)))
    wspt = (pen * urgency_days) / max(10.0, rem_work)

    # ECN pre-build boost: if product switches S1 material soon (e.g. IC-WIFI -> IC-WIFI2) and old part is in stock
    ecn_boost = 0
    for e in world.ecn_facts:
        if e.product == prod and e.effective_day is not None and today < e.effective_day <= today + 6:
            ecn_boost = 1

    return (after_horizon, -rush if due - today <= 5 else 0, -ecn_boost, -wspt, due, -pen, oid)


def _schedule_single_day(
    world: WorldState,
    proj: ProjectionResult,
    overtime: dict[str, int],
    ordered_orders: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, int]], dict[str, float]]:
    """Build feasible today's runs given overtime, grouping setups when urgency allows."""
    d = world.day
    stations = world.master["stations"]
    stock = world.stock_after_arrivals_and_holds(d)
    last_prod = dict(world.briefing.get("last_product_on_station", {}))
    wip = {o["id"]: {k: int(v) for k, v in o.get("wip", {}).items()} for o in ordered_orders}
    targets = {o["id"]: world.target_input_per_stage(o, d) for o in ordered_orders}
    cap = {s: float(world.station_capacity(s, d, overtime.get(s, 0))) for s in world.station_order}
    used = {s: 0.0 for s in world.station_order}

    runs: list[dict[str, Any]] = []

    for s in world.station_order:
        if cap[s] - used[s] <= 0:
            continue
        setup_min = int(stations[s]["setup_min"])

        # Collect eligible orders at station s in priority order
        # First pass: take highest-priority order, then greedily batch any same-product orders
        # within the top urgency tier to avoid repeated setups.
        remaining_cands = [
            o for o in ordered_orders if s in world.route_stations(o["product"])
        ]

        while remaining_cands and (cap[s] - used[s]) > 0:
            # Prefer an order matching last_prod[s] ONLY if it's similarly urgent (not behind a rush/overdue order)
            chosen_idx = 0
            top_o = remaining_cands[0]
            top_due = int(top_o["due"])
            top_rush = bool(top_o.get("rush"))
            if last_prod.get(s) is not None and top_o["product"] != last_prod[s] and not top_rush and top_due > d + 1:
                # Look for same-product order that is also due within <= last_day and not much lower priority
                for idx, cand in enumerate(remaining_cands[:4]):
                    if cand["product"] == last_prod[s] and int(cand["due"]) <= world.last_day:
                        # Check if cand can actually run >0 units with material & avail
                        prod_c = cand["product"]
                        route_c = world.route_stations(prod_c)
                        si = route_c.index(s)
                        av_c = (
                            targets[cand["id"]][s] - wip[cand["id"]][s]
                            if si == 0
                            else wip[cand["id"]][route_c[si - 1]] - wip[cand["id"]][s]
                        )
                        bom_c = [l for l in world.effective_bom(prod_c, d) if l[2] == s]
                        mq_c = min([int(stock.get(m, 0.0) // q) for m, q, _ in bom_c] or [10**9])
                        if min(av_c, mq_c) > 0:
                            chosen_idx = idx
                            break

            o = remaining_cands.pop(chosen_idx)
            oid = o["id"]
            prod = o["product"]
            route = world.route_stations(prod)
            idx = route.index(s)
            if idx == 0:
                avail = targets[oid][s] - wip[oid][s]
            else:
                avail = wip[oid][route[idx - 1]] - wip[oid][s]
            if avail <= 0:
                continue

            ct = world.cycle_time(prod, s)
            setup = 0 if last_prod.get(s) == prod else setup_min
            cap_left = cap[s] - used[s]
            if cap_left <= setup:
                continue
            cap_qty = int((cap_left - setup - 1e-9) // ct)
            bom = [l for l in world.effective_bom(prod, d) if l[2] == s]
            mat_qty = min([int(stock.get(m, 0.0) // q) for m, q, _ in bom] or [10**9])

            q = min(avail, cap_qty, mat_qty)
            if q <= 0:
                continue

            runs.append({"order": oid, "station": s, "qty": int(q)})
            used[s] += setup + q * ct
            last_prod[s] = prod
            for m, per_u, _ in bom:
                stock[m] = stock.get(m, 0.0) - per_u * q
            good = int(round(q * (1.0 - world.scrap_rate(s, prod, d))))
            wip[oid][s] += good

    return runs, wip, stock


def _lookahead_penalty(
    world: WorldState,
    proj: ProjectionResult,
    today_wip: dict[str, dict[str, int]],
    today_stock: dict[str, float],
    ordered_orders: list[dict[str, Any]],
    horizon_days: int = 4,
) -> float:
    """Simulate days [today .. today + horizon_days - 1] to measure near-term late penalties."""
    d0 = world.day
    stations = world.master["stations"]
    wip = {oid: dict(w) for oid, w in today_wip.items()}
    stock = dict(today_stock)
    last_prod = dict(world.briefing.get("last_product_on_station", {}))
    targets = {o["id"]: world.target_input_per_stage(o, d0) for o in ordered_orders}
    done_orders: set[str] = set()
    total_pen = 0.0

    # Score day d0 completions first
    for o in ordered_orders:
        oid = o["id"]
        last_st = world.route_stations(o["product"])[-1]
        if wip[oid][last_st] >= int(o["qty"]):
            done_orders.add(oid)
        elif d0 >= int(o["due"]):
            total_pen += float(o["penalty_per_day"])

    # Simulate subsequent days without overtime
    for offset in range(1, horizon_days):
        d = d0 + offset
        if d > world.last_day:
            break
        # Add PO receipts and holds for day d
        for po in world.po_etas.values():
            if po.estimated_day == d:
                stock[po.material] = stock.get(po.material, 0.0) + po.qty
        for (mat, hd), hq in world.holds_by_mat_day.items():
            if hd == d:
                stock[mat] = max(0.0, stock.get(mat, 0.0) - min(float(hq), stock.get(mat, 0.0)))

        for s in world.station_order:
            cap_left = float(world.station_capacity(s, d, overtime=0))
            setup_min = int(stations[s]["setup_min"])
            for o in ordered_orders:
                oid = o["id"]
                if oid in done_orders:
                    continue
                prod = o["product"]
                route = world.route_stations(prod)
                if s not in route:
                    continue
                idx = route.index(s)
                avail = (
                    targets[oid][s] - wip[oid][s]
                    if idx == 0
                    else wip[oid][route[idx - 1]] - wip[oid][s]
                )
                if avail <= 0:
                    continue
                ct = world.cycle_time(prod, s)
                setup = 0 if last_prod.get(s) == prod else setup_min
                if cap_left <= setup:
                    continue
                cap_qty = int((cap_left - setup) // ct)
                bom = [l for l in world.effective_bom(prod, d) if l[2] == s]
                mat_qty = min([int(stock.get(m, 0.0) // q) for m, q, _ in bom] or [10**9])
                q = min(avail, cap_qty, mat_qty)
                if q <= 0:
                    continue
                cap_left -= setup + q * ct
                last_prod[s] = prod
                for m, per_u, _ in bom:
                    stock[m] = stock.get(m, 0.0) - per_u * q
                wip[oid][s] += int(round(q * (1.0 - world.scrap_rate(s, prod, d))))

        for o in ordered_orders:
            oid = o["id"]
            if oid in done_orders:
                continue
            last_st = world.route_stations(o["product"])[-1]
            if wip[oid][last_st] >= int(o["qty"]):
                done_orders.add(oid)
            elif d >= int(o["due"]):
                total_pen += float(o["penalty_per_day"])

    return total_pen


def schedule_today(
    world: WorldState,
    proj: ProjectionResult,
    allow_overtime: bool = True,
) -> ScheduleResult:
    """Schedule today's station runs and targeted overtime (R3)."""
    open_orders = list(world.briefing.get("orders", []))
    ordered = sorted(
        open_orders,
        key=lambda o: _order_priority_score(o, world, proj, world.day),
    )

    overtime: dict[str, int] = {}
    rationale: dict[str, str] = {}
    base_runs, base_wip, base_stock = _schedule_single_day(world, proj, overtime, ordered)
    if not allow_overtime or not ordered:
        return ScheduleResult(runs=base_runs, overtime=overtime, overtime_rationale=rationale)

    ot_cost_per_min = float(master_ot := world.master.get("overtime", {}).get("cost_per_min", 3.0))
    base_pen = _lookahead_penalty(world, proj, base_wip, base_stock, ordered, horizon_days=6)

    # Evaluate bottleneck stations first (S2, S5), then S1, S4, S3, S6
    eval_order = [s for s in ["S2", "S5", "S1", "S4", "S3", "S6"] if s in world.station_order]
    for st in eval_order:
        if world.is_confirmed_down(st, world.day):
            continue
        # Only try overtime if there are orders at risk or due within 5 days
        urgent = [
            o for o in ordered
            if (int(o["due"]) <= world.day + 5 or (proj.orders.get(o["id"]) and proj.orders[o["id"]].predicted_late_days > 0))
            and int(o["due"]) <= world.last_day
            and st in world.route_stations(o["product"])
        ]
        if not urgent:
            continue

        best_ot = 0
        best_net_saving = 0.0
        for step in (30, 60, 90, 120):
            cand_ot = dict(overtime)
            cand_ot[st] = step
            _, cand_wip, cand_stock = _schedule_single_day(world, proj, cand_ot, ordered)
            cand_pen = _lookahead_penalty(world, proj, cand_wip, cand_stock, ordered, horizon_days=6)
            pen_saved = base_pen - cand_pen
            ot_cost = step * ot_cost_per_min
            net = pen_saved - ot_cost
            if net > best_net_saving and pen_saved > ot_cost * 1.1:
                best_net_saving = net
                best_ot = step
                best_pen_saved = pen_saved
        if best_ot > 0:
            overtime[st] = best_ot
            rationale[st] = (
                f"{best_ot} min overtime (RM {best_ot * ot_cost_per_min:.0f}) saves ~RM {best_pen_saved:,.0f} "
                f"in 6-day late penalties"
            )
            # Recompute base for subsequent stations
            base_runs, base_wip, base_stock = _schedule_single_day(world, proj, overtime, ordered)
            base_pen = _lookahead_penalty(world, proj, base_wip, base_stock, ordered, horizon_days=6)

    final_runs, _, _ = _schedule_single_day(world, proj, overtime, ordered)
    return ScheduleResult(runs=final_runs, overtime=overtime, overtime_rationale=rationale)
