"""Exact local simulator mirror and security/feasibility plan validator (T3, S1)."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from planner.config import Settings, get_settings
from planner.state.world import WorldState


@dataclass
class ValidationResult:
    is_valid: bool
    errors: list[str]
    warnings: list[str]
    sanitized_plan: dict[str, Any]
    predicted_sim: dict[str, Any]


def round_purchase_qty(qty: int, moq: int, multiple: int) -> int:
    q = max(int(qty), int(moq))
    return int(math.ceil(q / int(multiple)) * int(multiple))


def simulate_day_local(world: WorldState, plan: dict[str, Any]) -> dict[str, Any]:
    """Mirror sim.py:_run() exact order of operations for day d using WorldState."""
    d = world.day
    master = world.master
    stations = master["stations"]
    products = master["products"]
    materials = master["materials"]
    ot_max = int(master.get("overtime", {}).get("max_min_per_station_per_day", 120))
    ot_cost_per_min = float(master.get("overtime", {}).get("cost_per_min", 3.0))
    hold_rate = float(master.get("costs", {}).get("holding_rate_per_day", 0.0005))
    exp_lead = int(master.get("expedite", {}).get("lead_days", 2))
    exp_prem = float(master.get("expedite", {}).get("price_factor", 1.5))
    station_order = sorted(stations.keys())

    res: dict[str, Any] = {
        "day": d,
        "runs": [],
        "purchases": [],
        "warnings": [],
        "capacity_used": {},
        "arrivals": [],
        "holds": [],
    }

    # 1. Arrivals
    stock: dict[str, float] = {k: float(v) for k, v in world.briefing.get("stock", {}).items()}
    for po in world.po_etas.values():
        if po.estimated_day <= d:
            stock[po.material] = stock.get(po.material, 0.0) + po.qty
            res["arrivals"].append({"po": po.po_id, "material": po.material, "qty": po.qty})

    # 2. Quality holds
    for (mat, hd), hqty in world.holds_by_mat_day.items():
        if hd == d:
            q = min(float(hqty), stock.get(mat, 0.0))
            stock[mat] = max(0.0, stock.get(mat, 0.0) - q)
            res["holds"].append({"material": mat, "qty": q})

    # 3. Purchases
    expedite_cost = 0.0
    purchase_value = 0.0
    for pu in plan.get("purchases", []):
        m = pu.get("material")
        sup = pu.get("supplier")
        qty = int(pu.get("qty", 0))
        m_info = materials.get(m)
        opts = [o for o in (m_info["supplier_options"] if m_info else []) if o["supplier"] == sup]
        if not opts or qty <= 0:
            res["warnings"].append(f"purchase rejected: {pu}")
            continue
        opt = opts[0]
        r_qty = round_purchase_qty(qty, int(opt["moq"]), int(opt["order_multiple"]))
        exp = bool(pu.get("expedite", False))
        lead = exp_lead if exp else int(opt["lead_days"])
        unit_cost = float(m_info["unit_cost"])
        pf = float(opt["price_factor"])
        if exp:
            expedite_cost += r_qty * unit_cost * pf * (exp_prem - 1.0)
        purchase_value += r_qty * unit_cost * (exp_prem if exp else pf)
        res["purchases"].append(
            {
                "material": m,
                "supplier": sup,
                "qty": r_qty,
                "arrival_day": d + lead,
                "expedite": exp,
            }
        )

    # 4. Overtime
    ot_in = plan.get("overtime", {}) or {}
    ot = {s: min(max(0, int(v)), ot_max) for s, v in ot_in.items() if s in stations}
    overtime_cost = sum(v * ot_cost_per_min for v in ot.values())

    # 5. Capacity
    cap = {s: world.station_capacity(s, d, ot.get(s, 0)) for s in stations}
    used = {s: 0.0 for s in stations}
    last_prod = dict(world.briefing.get("last_product_on_station", {}))

    # Deep copy orders WIP
    orders_map: dict[str, dict[str, Any]] = {
        o["id"]: {
            "id": o["id"],
            "product": o["product"],
            "qty": int(o["qty"]),
            "due": int(o["due"]),
            "penalty_per_day": float(o["penalty_per_day"]),
            "rush": bool(o.get("rush", False)),
            "done": {k: int(v) for k, v in o.get("wip", {}).items()},
            "status": "OPEN",
        }
        for o in world.briefing.get("orders", [])
    }

    # 6. Runs sorted by station order (S1..S6), keeping submitted order within a station
    runs = sorted(
        list(plan.get("runs", [])),
        key=lambda r: station_order.index(r.get("station")) if r.get("station") in stations else 99,
    )
    shortage_events = 0
    shortage_units = 0

    for r in runs:
        oid = r.get("order")
        s = r.get("station")
        want = int(r.get("qty", 0))
        o = orders_map.get(oid)
        rr: dict[str, Any] = {
            "order": oid,
            "station": s,
            "requested": want,
            "done": 0,
            "limited_by": None,
        }
        if not o or o["status"] != "OPEN" or s not in products[o["product"]]["routing_min_per_unit"] or want <= 0:
            rr["limited_by"] = "invalid"
            res["runs"].append(rr)
            continue

        prod = o["product"]
        route = list(products[prod]["routing_min_per_unit"].keys())
        idx = route.index(s)
        ct = float(products[prod]["routing_min_per_unit"][s])
        if idx == 0:
            avail = math.ceil(o["qty"] * 1.15) - o["done"][s]
        else:
            avail = o["done"][route[idx - 1]] - o["done"][s]

        setup = 0 if last_prod.get(s) == prod else int(stations[s]["setup_min"])
        cap_left = cap[s] - used[s]
        cap_qty = int((cap_left - setup) // ct) if cap_left > setup else 0
        bom = [l for l in world.effective_bom(prod, d) if l[2] == s]
        mat_qty = min([int(stock.get(m, 0.0) // q) for m, q, _ in bom] or [10**9])

        qty = min(want, max(avail, 0), cap_qty, mat_qty)
        if qty < want:
            rr["limited_by"] = min(
                [("wip_or_order", avail), ("capacity", cap_qty), ("material", mat_qty)],
                key=lambda x: x[1],
            )[0]
        if qty <= 0:
            if rr["limited_by"] == "material":
                shortage_events += 1
                shortage_units += want
            res["runs"].append(rr)
            continue

        if rr["limited_by"] == "material":
            shortage_events += 1
            shortage_units += want - qty

        used[s] += setup + qty * ct
        last_prod[s] = prod
        for m, q, _ in bom:
            stock[m] = stock.get(m, 0.0) - q * qty
        good = int(round(qty * (1.0 - world.scrap_rate(s, prod, d))))
        o["done"][s] += good
        rr["done"] = good
        rr["scrapped"] = qty - good
        res["runs"].append(rr)

    res["capacity_used"] = {
        s: {"used": round(used[s], 1), "capacity": cap[s]} for s in stations
    }

    # 7. Completions & 8. Late penalties & 9. Holding
    orders_done_today = 0
    late_penalty_today = 0.0
    open_late_orders: list[str] = []
    for o in orders_map.values():
        last_st = list(products[o["product"]]["routing_min_per_unit"].keys())[-1]
        if o["done"][last_st] >= o["qty"]:
            o["status"] = "DONE"
            orders_done_today += 1
        elif d >= o["due"]:
            late_penalty_today += o["penalty_per_day"]
            open_late_orders.append(o["id"])

    holding_today = sum(
        v * float(materials[m]["unit_cost"]) for m, v in stock.items() if v > 0 and m in materials
    ) * hold_rate

    res["predicted_costs"] = {
        "late_penalty": round(late_penalty_today, 2),
        "overtime": round(overtime_cost, 2),
        "expedite": round(expedite_cost, 2),
        "holding": round(holding_today, 2),
        "purchase_value": round(purchase_value, 2),
    }
    res["predicted_kpis"] = {
        "orders_done_today": orders_done_today,
        "open_late_orders": open_late_orders,
        "shortage_events": shortage_events,
        "shortage_units": shortage_units,
    }
    res["end_stock"] = stock
    res["end_orders"] = orders_map
    res["end_last_product"] = last_prod
    return res


def limited_runs(result: dict[str, Any]) -> bool:
    return any(run.get("limited_by") is not None for run in result["runs"])


def trim_runs_to_execution(
    world: WorldState, plan: dict[str, Any], result: dict[str, Any]
) -> dict[str, Any]:
    """Keep only input units the execution processed, in simulator execution order."""
    runs = sorted(plan["runs"], key=lambda run: world.station_order.index(run["station"]))
    trimmed = []
    for run, actual in zip(runs, result["runs"], strict=True):
        if (run["order"], run["station"], run["qty"]) != (
            actual["order"], actual["station"], actual["requested"]
        ):
            raise ValueError("Execution preview does not match the plan")
        # sim.py:229–235 consumes all processed units, including scrap.
        processed = actual["done"] + actual.get("scrapped", 0)
        if processed > 0:
            trimmed.append({**run, "qty": processed})
    return {**plan, "runs": trimmed}


def validate_plan(
    world: WorldState,
    plan: dict[str, Any],
    settings: Settings | None = None,
    existing_submission: bool = False,
    approved_caps_override: bool = False,
) -> ValidationResult:
    """Validate and sanitize an outgoing plan against all Section 13.5 rules."""
    cfg = settings or get_settings()
    errors: list[str] = []
    warnings: list[str] = []

    if existing_submission:
        errors.append(f"Submission already recorded for day {world.day}")

    # 1. Shape & day
    if not isinstance(plan, dict):
        errors.append("Plan must be a dict")
        return ValidationResult(False, errors, warnings, {"day": world.day, "runs": [], "overtime": {}, "purchases": []}, {})

    if plan.get("day") != world.day:
        errors.append(f"Plan day {plan.get('day')} != world.day {world.day}")

    raw_runs = plan.get("runs", [])
    raw_overtime = plan.get("overtime", {}) or {}
    raw_purchases = plan.get("purchases", [])

    if not isinstance(raw_runs, list) or not isinstance(raw_purchases, list) or not isinstance(raw_overtime, dict):
        errors.append("Invalid types for runs/purchases/overtime")
        return ValidationResult(False, errors, warnings, {"day": world.day, "runs": [], "overtime": {}, "purchases": []}, {})

    stations = world.master["stations"]
    products = world.master["products"]
    materials = world.master["materials"]
    orders_by_id = {o["id"]: o for o in world.briefing.get("orders", [])}

    # 2. Validate overtime (no overtime on confirmed DOWN station; 0..120 int)
    clean_ot: dict[str, int] = {}
    for st, mins in raw_overtime.items():
        if st not in stations:
            errors.append(f"Unknown station in overtime: {st}")
            continue
        if not isinstance(mins, (int, float)) or int(mins) < 0 or int(mins) > 120:
            errors.append(f"Invalid overtime minutes for {st}: {mins}")
            continue
        m_int = int(mins)
        if m_int > 0 and world.is_confirmed_down(st, world.day):
            errors.append(f"Physical realism violation: overtime requested on confirmed DOWN station {st}")
            continue
        if m_int > 0:
            clean_ot[st] = m_int

    # 3. Validate purchases
    clean_purchases: list[dict[str, Any]] = []
    total_purchase_val = 0.0
    total_exp_premium = 0.0
    for pu in raw_purchases:
        m = pu.get("material")
        sup = pu.get("supplier")
        qty = pu.get("qty", 0)
        exp = bool(pu.get("expedite", False))
        if m not in materials:
            errors.append(f"Unknown material in purchase: {m}")
            continue
        opts = [o for o in materials[m]["supplier_options"] if o["supplier"] == sup]
        if not opts:
            errors.append(f"Invalid supplier {sup} for material {m}")
            continue
        if not isinstance(qty, (int, float)) or int(qty) <= 0:
            errors.append(f"Purchase qty must be positive for {m}: {qty}")
            continue
        opt = opts[0]
        r_qty = round_purchase_qty(int(qty), int(opt["moq"]), int(opt["order_multiple"]))
        if r_qty != int(qty):
            warnings.append(f"Rounded purchase qty for {m} from {qty} to {r_qty}")
        unit_cost = float(materials[m]["unit_cost"])
        pf = float(opt["price_factor"])
        if exp:
            total_exp_premium += r_qty * unit_cost * pf * 0.5
        total_purchase_val += r_qty * unit_cost * (1.5 if exp else pf)
        clean_purchases.append(
            {"material": m, "supplier": sup, "qty": r_qty, "expedite": exp}
        )

    if not approved_caps_override:
        if total_purchase_val > cfg.max_purchase_value_rm:
            errors.append(
                f"Total purchase value RM {total_purchase_val:,.2f} exceeds safety cap RM {cfg.max_purchase_value_rm:,.2f}"
            )
        if total_exp_premium > cfg.max_expedite_premium_rm:
            errors.append(
                f"Total expedite premium RM {total_exp_premium:,.2f} exceeds safety cap RM {cfg.max_expedite_premium_rm:,.2f}"
            )

    # 4. Validate runs (order open, station in route, positive int, 115% cap, WIP precedence, capacity, material)
    clean_runs: list[dict[str, Any]] = []
    for r in raw_runs:
        oid = r.get("order")
        st = r.get("station")
        qty = r.get("qty", 0)
        if oid not in orders_by_id:
            errors.append(f"Order not open/unknown: {oid}")
            continue
        prod = orders_by_id[oid]["product"]
        route = list(products[prod]["routing_min_per_unit"].keys())
        if st not in route:
            errors.append(f"Station {st} not in route for {prod} (order {oid})")
            continue
        if not isinstance(qty, int) or qty <= 0:
            errors.append(f"Run qty must be positive int for {oid}@{st}: {qty}")
            continue
        clean_runs.append({"order": oid, "station": st, "qty": qty})

    sanitized = {
        "day": world.day,
        "runs": clean_runs,
        "overtime": clean_ot,
        "purchases": clean_purchases,
    }
    sim_out = simulate_day_local(world, sanitized)

    # Verify against simulation results (capacity, WIP/115%, material cuts)
    for rr in sim_out["runs"]:
        if rr["limited_by"] == "invalid":
            errors.append(f"Invalid run in simulation: {rr}")
        elif rr["limited_by"] in ("capacity", "material", "wip_or_order"):
            errors.append(
                f"Run {rr['order']}@{rr['station']} requested={rr['requested']} cut by {rr['limited_by']} (done={rr['done']})"
            )

    return ValidationResult(
        is_valid=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        sanitized_plan=sanitized,
        predicted_sim=sim_out,
    )
