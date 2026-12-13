"""Replenishment and expedite purchasing optimizer (T5, R2)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from planner.planning.projection import ProjectionResult
from planner.planning.validator import round_purchase_qty
from planner.state.world import WorldState


@dataclass
class PurchaseRecommendation:
    material: str
    supplier: str
    qty: int
    expedite: bool
    arrival_day: int
    purchase_value_rm: float
    expedite_premium_rm: float
    reason: str
    affected_orders: list[str] = field(default_factory=list)
    penalty_avoided_rm: float = 0.0
    trace_steps: list[str] = field(default_factory=list)


def _last_active_day_for_material(world: WorldState, material: str) -> int:
    """Find the last day in [today..last_day] where any product's effective BOM uses `material`."""
    last_used = 0
    for d in range(world.day, world.last_day + 1):
        if material in world.active_materials_on_day(d):
            last_used = d
    return last_used


def _compute_firm_only_trajectory(
    world: WorldState,
    proj: ProjectionResult,
    material: str,
) -> list[tuple[int, float, float, dict[str, float]]]:
    """Return [(day, closing_incl_forecast, closing_firm_only, demand_by_order)] for horizon."""
    ms = proj.materials[material]
    out: list[tuple[int, float, float, dict[str, float]]] = []
    firm_bal = ms.opening_stock
    for row in ms.rows:
        firm_bal = firm_bal + row.receipts - row.holds - row.firm_demand
        out.append((row.day, row.closing, round(firm_bal, 3), row.demand_by_order))
    return out


def choose_purchases(
    world: WorldState,
    proj: ProjectionResult,
    allow_expedite: bool = True,
) -> tuple[list[dict[str, Any]], list[PurchaseRecommendation]]:
    """Decide today's purchases (normal and bridge expedites) with printable trace per material."""
    today = world.day
    last_day = world.last_day
    materials = world.master["materials"]
    exp_lead = int(world.master.get("expedite", {}).get("lead_days", 2))

    purchases_payload: list[dict[str, Any]] = []
    recs: list[PurchaseRecommendation] = []

    for mat, m_info in sorted(materials.items()):
        last_active = _last_active_day_for_material(world, mat)
        if last_active < today:
            # Material is completely obsolete for remainder of run
            continue

        opts = m_info["supplier_options"]
        kl_opt = next((o for o in opts if o["supplier"] == "KLTRADE"), None)
        pa_opt = next((o for o in opts if o["supplier"] == "PACIFIC-ASIA"), None)
        normal_opt = kl_opt if kl_opt is not None else pa_opt
        if normal_opt is None:
            continue

        normal_lead = int(normal_opt["lead_days"])
        moq = int(normal_opt["moq"])
        mult = int(normal_opt["order_multiple"])
        pf = float(normal_opt["price_factor"])
        unit_cost = float(m_info["unit_cost"])

        traj = _compute_firm_only_trajectory(world, proj, mat)
        trace: list[str] = [
            f"{mat}: stock={proj.materials[mat].opening_stock:.1f}, open_PO={proj.materials[mat].open_po_qty}, last_active=Day {last_active}"
        ]

        # Track open PO arrival days for this material (including historical risk buffer for overseas)
        pa_risk = 2 if (pa_opt is not None and kl_opt is None) else 0
        open_po_arrivals = sorted(
            po.estimated_day + (int(round(po.risk_buffer_days)) if po.supplier == "PACIFIC-ASIA" else 0)
            for po in world.po_etas.values()
            if po.material == mat
        )
        earliest_normal_arrival = min(
            [today + normal_lead + pa_risk] + [d for d in open_po_arrivals if d >= today + exp_lead]
        )

        expedited_qty_today = 0

        # --- 1. Bridge Expedite Check (lead = 2 days) ---
        # Only inspect days >= today + exp_lead, because an expedite ordered today arrives on today + exp_lead.
        if allow_expedite and today + exp_lead <= last_active:
            bridge_start = today + exp_lead
            bridge_end = min(last_active, earliest_normal_arrival - 1)
            if bridge_end >= bridge_start:
                firm_bridge_min = min(
                    (cf for d, _, cf, _ in traj if bridge_start <= d <= bridge_end),
                    default=0.0,
                )
                firm_short = max(0.0, -firm_bridge_min)
                if firm_short > 0.5:
                    # Estimate penalty avoided across affected orders (include orders starved before bridge_start whose deficit persists)
                    blocked_orders: dict[str, int] = {}
                    for d, _, cf, d_orders in traj:
                        if today <= d <= bridge_end and cf < -1e-6:
                            for oid in d_orders:
                                if oid not in blocked_orders:
                                    blocked_orders[oid] = d

                    penalty_avoided = 0.0
                    effective_wait_until = min(last_day + 1, earliest_normal_arrival)
                    for oid, short_day in blocked_orders.items():
                        op = proj.orders.get(oid)
                        if op is not None:
                            start_pen_day = max(bridge_start, short_day, op.due)
                            days_saved = max(0, effective_wait_until - start_pen_day)
                            if days_saved > 0:
                                penalty_avoided += op.penalty_per_day * days_saved

                    days_earlier = max(0, effective_wait_until - bridge_start)
                    # For overseas-only parts where normal lead won't arrive before horizon end,
                    # include near-term forecast buffer if expediting anyway to avoid a second MOQ trip.
                    desired_bridge = firm_short
                    if kl_opt is None and today + normal_lead > last_active:
                        all_bridge_min = min(
                            (ca for d, ca, _, _ in traj if bridge_start <= d <= last_active),
                            default=0.0,
                        )
                        desired_bridge = max(firm_short, min(firm_short * 1.5, max(0.0, -all_bridge_min) * 0.7))

                    exp_qty = round_purchase_qty(int(desired_bridge + 0.999), moq, mult)
                    exp_prem = round(exp_qty * unit_cost * pf * 0.5, 2)
                    exp_val = round(exp_qty * unit_cost * 1.5, 2)
                    trace.append(
                        f"Bridge check [Day {bridge_start}..{bridge_end}]: firm_short={firm_short:.1f}, "
                        f"exp_qty={exp_qty}, exp_prem=RM{exp_prem:.2f}, pen_avoided=RM{penalty_avoided:.2f}"
                    )
                    if penalty_avoided > exp_prem * 1.1 and days_earlier >= 1:
                        purchases_payload.append(
                            {
                                "material": mat,
                                "supplier": normal_opt["supplier"],
                                "qty": exp_qty,
                                "expedite": True,
                            }
                        )
                        recs.append(
                            PurchaseRecommendation(
                                material=mat,
                                supplier=normal_opt["supplier"],
                                qty=exp_qty,
                                expedite=True,
                                arrival_day=today + exp_lead,
                                purchase_value_rm=exp_val,
                                expedite_premium_rm=exp_prem,
                                reason=(
                                    f"Bridge expedite before normal arrival Day {earliest_normal_arrival}: "
                                    f"avoids ~RM {penalty_avoided:,.0f} late penalty vs RM {exp_prem:,.0f} premium"
                                ),
                                affected_orders=sorted(blocked_orders.keys()),
                                penalty_avoided_rm=round(penalty_avoided, 2),
                                trace_steps=list(trace),
                            )
                        )
                        expedited_qty_today = exp_qty

        # --- 2. Normal Replenishment ---
        normal_arr = today + normal_lead
        if normal_arr > last_active:
            continue

        if kl_opt is not None:
            # Local supplier: normal purchase price is NOT scored and holding is 0.05%/day.
            # Buy generously (6-day cover + 1.55x safety) so rush orders, holds, and truck delays never starve production.
            review_buf = 6
            cover_until = min(last_active, normal_arr + review_buf)
            safety_mult = 1.55
        else:
            # Overseas-only (14-15 day lead): cover up to last_active on Day 1 / early horizon
            cover_until = last_active
            safety_mult = 1.15

        # Compute min closing across [normal_arr .. cover_until], adding back any expedited qty placed today
        window_rows = [
            (d, c_all + expedited_qty_today, c_firm + expedited_qty_today)
            for d, c_all, c_firm, _ in traj
            if normal_arr <= d <= cover_until
        ]
        if not window_rows:
            continue

        min_closing_all = min(c_all for _, c_all, _ in window_rows)
        min_closing_firm = min(c_firm for _, _, c_firm in window_rows)

        # Avoid ordering forecast demand right at end of horizon if obsolete risk is high
        # Near end of run (last 4 days), cover firm demand strictly + minimal forecast
        days_left_in_run = last_day - normal_arr
        if days_left_in_run <= 3:
            target_gap = max(0.0, -min_closing_firm)
        else:
            # Blend firm gap and total gap (firm + forecast)
            raw_gap = max(0.0, -min_closing_all)
            target_gap = raw_gap * safety_mult if raw_gap > 0 else 0.0

        # Never order beyond remaining active days' firm+forecast if an ECN phases this material out
        if last_active < last_day:
            # Cap order at firm + 50% forecast before ECN cutoff
            end_c_firm = [c_firm + expedited_qty_today for d, _, c_firm, _ in traj if d == last_active]
            end_c_all = [c_all + expedited_qty_today for d, c_all, _, _ in traj if d == last_active]
            if end_c_firm and end_c_all:
                max_safe = max(0.0, -end_c_firm[0]) + 0.6 * max(0.0, end_c_firm[0] - end_c_all[0])
                target_gap = min(target_gap, max_safe)

        if target_gap > 1.0:
            norm_qty = round_purchase_qty(int(target_gap + 0.999), moq, mult)
            norm_val = round(norm_qty * unit_cost * pf, 2)
            trace.append(
                f"Normal order ({normal_opt['supplier']}, lead={normal_lead}d -> Day {normal_arr}): "
                f"gap={target_gap:.1f} -> rounded={norm_qty}"
            )
            purchases_payload.append(
                {
                    "material": mat,
                    "supplier": normal_opt["supplier"],
                    "qty": norm_qty,
                    "expedite": False,
                }
            )
            recs.append(
                PurchaseRecommendation(
                    material=mat,
                    supplier=normal_opt["supplier"],
                    qty=norm_qty,
                    expedite=False,
                    arrival_day=normal_arr,
                    purchase_value_rm=norm_val,
                    expedite_premium_rm=0.0,
                    reason=(
                        f"Cover projected demand through Day {cover_until} "
                        f"(gap {target_gap:.0f} u, rounded to {norm_qty} u)"
                    ),
                    affected_orders=proj.materials[mat].affected_orders,
                    penalty_avoided_rm=0.0,
                    trace_steps=list(trace),
                )
            )

    return purchases_payload, recs
