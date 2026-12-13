"""Safe deterministic fallback plan when LLM or full planner exceeds budget (S2)."""
from __future__ import annotations

import math
from typing import Any

from planner.planning.validator import round_purchase_qty, validate_plan
from planner.state.world import WorldState


def build_fallback_plan(world: WorldState) -> dict[str, Any]:
    """Conservative, fast, validator-clean plan: no expedites, no overtime, local-first replenishment."""
    d = world.day
    master = world.master
    stations = master["stations"]
    products = master["products"]
    materials = master["materials"]

    cap = {s: float(world.station_capacity(s, d, overtime=0)) for s in world.station_order}
    stock = world.stock_after_arrivals_and_holds(d)
    last_prod = dict(world.briefing.get("last_product_on_station", {}))
    orders = sorted(
        world.briefing.get("orders", []),
        key=lambda o: (0 if o.get("rush") else 1, int(o["due"]), -float(o["penalty_per_day"]), o["id"]),
    )
    wip = {o["id"]: {k: int(v) for k, v in o.get("wip", {}).items()} for o in orders}
    targets = {o["id"]: world.target_input_per_stage(o, d) for o in orders}

    runs: list[dict[str, Any]] = []
    for s in world.station_order:
        setup_min = int(stations[s]["setup_min"])
        for o in orders:
            oid = o["id"]
            prod = o["product"]
            route = list(products[prod]["routing_min_per_unit"].keys())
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
            ct = float(products[prod]["routing_min_per_unit"][s])
            setup = 0 if last_prod.get(s) == prod else setup_min
            if cap[s] <= setup:
                continue
            cap_qty = int((cap[s] - setup) // ct)
            bom = [l for l in world.effective_bom(prod, d) if l[2] == s]
            mat_qty = min([int(stock.get(m, 0.0) // q) for m, q, _ in bom] or [10**9])
            q = min(avail, cap_qty, mat_qty)
            if q <= 0:
                continue
            runs.append({"order": oid, "station": s, "qty": int(q)})
            cap[s] -= setup + q * ct
            last_prod[s] = prod
            for m, per_u, _ in bom:
                stock[m] = stock.get(m, 0.0) - per_u * q
            wip[oid][s] += int(round(q * (1.0 - world.scrap_rate(s, prod, d))))

    # Simple replenishment: firm need - stock - open POs
    need: dict[str, float] = {}
    for o in orders:
        route = list(products[o["product"]]["routing_min_per_unit"].keys())
        first_st = route[0]
        rem = max(0, targets[o["id"]][first_st] - int(o["wip"].get(first_st, 0)))
        for m, per_u, _ in world.effective_bom(o["product"], d):
            need[m] = need.get(m, 0.0) + rem * per_u

    on_order: dict[str, int] = {}
    for po in world.po_etas.values():
        on_order[po.material] = on_order.get(po.material, 0) + po.qty

    buys: list[dict[str, Any]] = []
    cur_stock = world.briefing.get("stock", {})
    active_mats = world.active_materials_on_day(d)
    for m, n in sorted(need.items()):
        if m not in materials or m not in active_mats:
            continue
        short = n - float(cur_stock.get(m, 0.0)) - on_order.get(m, 0)
        if short > 0:
            opt = sorted(materials[m]["supplier_options"], key=lambda x: x["lead_days"])[0]
            if d + int(opt["lead_days"]) <= world.last_day:
                r_qty = round_purchase_qty(int(math.ceil(short * 1.1)), int(opt["moq"]), int(opt["order_multiple"]))
                buys.append(
                    {"material": m, "supplier": opt["supplier"], "qty": r_qty, "expedite": False}
                )

    raw_plan = {"day": d, "runs": runs, "overtime": {}, "purchases": buys}
    val = validate_plan(world, raw_plan)
    return val.sanitized_plan
