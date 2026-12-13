"""Plain-language explanations, before/after draft diffs, and approval flagging (T10, R4)."""
from __future__ import annotations

import hashlib
from typing import Any

from planner.config import Settings, get_settings
from planner.models import (
    ApprovalItem,
    BreakdownFact,
    DraftDiff,
    EcnFact,
    Fact,
    PlanDraft,
    QualityHoldFact,
    Reason,
    SupplierDelayFact,
    YieldDropFact,
)
from planner.planning.projection import ProjectionResult
from planner.planning.purchasing import PurchaseRecommendation
from planner.planning.scheduler import ScheduleResult
from planner.state.world import WorldState


def compute_draft_diff(
    prev_draft: PlanDraft | None,
    new_payload: dict[str, Any],
    new_predicted_kpis: dict[str, Any],
    triggers: list[str],
) -> DraftDiff:
    if prev_draft is None:
        return DraftDiff(
            prev_draft_id=None,
            new_runs=list(new_payload.get("runs", [])),
            overtime_changes={
                s: {"old": 0, "new": int(v)}
                for s, v in (new_payload.get("overtime") or {}).items()
                if int(v) > 0
            },
            purchase_changes=[
                {"change": "added", **p} for p in new_payload.get("purchases", [])
            ],
            predicted_late_delta=0,
            predicted_cost_delta_rm=0.0,
            triggers=triggers,
        )

    old_p = prev_draft.payload
    old_runs = {(r["order"], r["station"]): r["qty"] for r in old_p.get("runs", [])}
    new_runs_map = {(r["order"], r["station"]): r["qty"] for r in new_payload.get("runs", [])}

    added_runs = [
        {"order": o, "station": s, "qty": q}
        for (o, s), q in new_runs_map.items()
        if (o, s) not in old_runs
    ]
    removed_runs = [
        {"order": o, "station": s, "qty": q}
        for (o, s), q in old_runs.items()
        if (o, s) not in new_runs_map
    ]
    changed_runs = [
        {"order": o, "station": s, "old_qty": old_runs[(o, s)], "new_qty": q}
        for (o, s), q in new_runs_map.items()
        if (o, s) in old_runs and old_runs[(o, s)] != q
    ]

    old_ot = old_p.get("overtime", {}) or {}
    new_ot = new_payload.get("overtime", {}) or {}
    ot_changes = {
        s: {"old": int(old_ot.get(s, 0)), "new": int(new_ot.get(s, 0))}
        for s in sorted(set(old_ot) | set(new_ot))
        if int(old_ot.get(s, 0)) != int(new_ot.get(s, 0))
    }

    old_pu = {
        (p["material"], p["supplier"], bool(p.get("expedite", False))): p["qty"]
        for p in old_p.get("purchases", [])
    }
    new_pu = {
        (p["material"], p["supplier"], bool(p.get("expedite", False))): p["qty"]
        for p in new_payload.get("purchases", [])
    }
    pu_changes: list[dict[str, Any]] = []
    for k, q in new_pu.items():
        if k not in old_pu:
            pu_changes.append(
                {"change": "added", "material": k[0], "supplier": k[1], "expedite": k[2], "qty": q}
            )
        elif old_pu[k] != q:
            pu_changes.append(
                {
                    "change": "updated",
                    "material": k[0],
                    "supplier": k[1],
                    "expedite": k[2],
                    "old_qty": old_pu[k],
                    "new_qty": q,
                }
            )
    for k, q in old_pu.items():
        if k not in new_pu:
            pu_changes.append(
                {"change": "removed", "material": k[0], "supplier": k[1], "expedite": k[2], "qty": q}
            )

    old_late = int(prev_draft.predicted_kpis.get("predicted_late_orders", 0))
    new_late = int(new_predicted_kpis.get("predicted_late_orders", 0))
    old_cost = float(prev_draft.predicted_kpis.get("predicted_day_cost_rm", 0.0))
    new_cost = float(new_predicted_kpis.get("predicted_day_cost_rm", 0.0))

    return DraftDiff(
        prev_draft_id=prev_draft.draft_id,
        new_runs=added_runs,
        removed_runs=removed_runs,
        changed_runs=changed_runs,
        overtime_changes=ot_changes,
        purchase_changes=pu_changes,
        predicted_late_delta=new_late - old_late,
        predicted_cost_delta_rm=round(new_cost - old_cost, 2),
        triggers=triggers,
    )


def build_reasons(
    world: WorldState,
    proj: ProjectionResult,
    purchase_recs: list[PurchaseRecommendation],
    sched: ScheduleResult,
    facts: list[Fact],
    approvals: list[ApprovalItem],
) -> list[Reason]:
    """Build deterministic template explanations strictly grounded in draft numbers and facts (§13.6)."""
    reasons: list[Reason] = []
    active_facts = [f for f in facts if f.status in ("confirmed", "pending") and f.superseded_by is None]
    approval_targets = {a.kind for a in approvals}

    # 1. Fact-driven reasons (breakdowns, supplier delays, ECNs, holds, yield)
    for f in active_facts:
        if f.day > world.day:
            continue
        p = f.payload
        if isinstance(p, BreakdownFact) and not p.retrospective and not p.already_fixed:
            loss_today = p.loss_min_per_day.get(world.day, 0)
            if loss_today > 0 or any(d >= world.day for d in p.loss_min_per_day):
                affected = [
                    op.order_id
                    for op in proj.orders.values()
                    if p.station in world.route_stations(op.product) and op.at_risk
                ][:5]
                reasons.append(
                    Reason(
                        target=f"station:{p.station}",
                        text=(
                            f"Station {p.station} outage/degradation (Day {f.day}: \"{f.evidence}\"). "
                            f"Effect: {p.station} capacity reduced by {loss_today} min today; "
                            f"affected at-risk orders: {', '.join(affected) or 'none'}. "
                            f"Plan keeps downstream stations fed and avoids overtime on DOWN stations."
                        ),
                        fact_ids=[f.fact_id],
                        numbers={"station": p.station, "loss_min_today": loss_today},
                    )
                )
        elif isinstance(p, SupplierDelayFact) and f.day == world.day:
            affected_pos = [
                po.po_id for po in world.po_etas.values() if f.fact_id in po.applied_delay_fact_ids
            ]
            reasons.append(
                Reason(
                    target=f"supplier:{p.supplier}",
                    text=(
                        f"{p.supplier} delay +{p.delay_days} working days for arrivals Day {p.arrival_from}"
                        f"{'–' + str(p.arrival_to) if p.arrival_to else '+'} (Day {f.day}: \"{f.evidence}\"). "
                        f"Effect: updated ETA for {len(affected_pos)} open PO(s) ({', '.join(affected_pos) or 'none'})."
                    ),
                    fact_ids=[f.fact_id],
                    numbers={"delay_days": p.delay_days, "affected_pos": len(affected_pos)},
                )
            )
        elif isinstance(p, EcnFact):
            eff = f"Day {p.effective_day}" if p.effective_day else "unresolved day"
            reasons.append(
                Reason(
                    target=f"ecn:{p.product}",
                    text=(
                        f"ECN {p.ecn_id or ''} for {p.product} effective {eff}: "
                        f"-{p.remove_material} +{p.add_material} x{p.add_qty} at {p.add_station} "
                        f"(Day {f.day}: \"{f.evidence}\"). Effective BOM updated from {eff}."
                    ),
                    fact_ids=[f.fact_id],
                    numbers={"effective_day": p.effective_day or 0, "add_qty": p.add_qty or 0},
                )
            )
        elif isinstance(p, QualityHoldFact) and p.day == world.day:
            reasons.append(
                Reason(
                    target=f"hold:{p.material}",
                    text=(
                        f"Quality hold on {p.qty} pcs of {p.material} on Day {p.day} "
                        f"(Day {f.day}: \"{f.evidence}\"). Stock reduced before today's runs."
                    ),
                    fact_ids=[f.fact_id],
                    numbers={"qty": p.qty, "day": p.day},
                )
            )
        elif isinstance(p, YieldDropFact) and world.day in p.days:
            reasons.append(
                Reason(
                    target=f"yield:{p.station}",
                    text=(
                        f"Yield drop at {p.station} ({p.product or 'all products'}) -> "
                        f"{p.scrap * 100:.1f}% scrap on Days {p.days} (Day {f.day}: \"{f.evidence}\"). "
                        f"Stage targets scaled up to compensate."
                    ),
                    fact_ids=[f.fact_id],
                    numbers={"scrap_pct": round(p.scrap * 100, 1)},
                )
            )

    # 2. Purchase reasons (especially expedites)
    for rec in purchase_recs:
        if rec.expedite or rec.purchase_value_rm >= 5000.0:
            needs_app = "Needs approval." if (rec.expedite or "large_purchase" in approval_targets) else "Routine replenishment."
            reasons.append(
                Reason(
                    target=f"purchase:{rec.material}",
                    text=(
                        f"{'EXPEDITE ' if rec.expedite else ''}Buy {rec.qty} pcs {rec.material} from {rec.supplier} "
                        f"(arrives Day {rec.arrival_day}). {rec.reason}. {needs_app}"
                    ),
                    fact_ids=[],
                    numbers={
                        "qty": rec.qty,
                        "arrival_day": rec.arrival_day,
                        "cost_rm": rec.expedite_premium_rm if rec.expedite else rec.purchase_value_rm,
                    },
                )
            )

    # 3. Overtime reasons
    for st, mins in sched.overtime.items():
        if mins > 0:
            reasons.append(
                Reason(
                    target=f"overtime:{st}",
                    text=f"Overtime {mins} min on {st}: {sched.overtime_rationale.get(st, 'relieve bottleneck')}.",
                    fact_ids=[],
                    numbers={"minutes": mins, "cost_rm": mins * 3.0},
                )
            )

    # 4. At-risk rush orders
    for op in proj.orders.values():
        if op.rush and op.at_risk:
            reasons.append(
                Reason(
                    target=f"order:{op.order_id}",
                    text=(
                        f"Rush order {op.order_id} ({op.product}, {op.qty} pcs, due Day {op.due}, "
                        f"RM {op.penalty_per_day:.0f}/day) at risk ({op.risk_reason or 'tight queue'}); "
                        f"expected finish Day {op.expected_finish_day or 'beyond horizon'}."
                    ),
                    fact_ids=[],
                    numbers={"qty": op.qty, "due": op.due, "penalty_per_day": op.penalty_per_day},
                )
            )

    return reasons


def flag_approvals(
    world: WorldState,
    proj: ProjectionResult,
    plan: dict[str, Any],
    purchase_recs: list[PurchaseRecommendation],
    sched: ScheduleResult,
    facts: list[Fact],
    settings: Settings | None = None,
) -> list[ApprovalItem]:
    """Generate ApprovalItem records according to §13.6 thresholds."""
    cfg = settings or get_settings()
    items: list[ApprovalItem] = []

    # 1. Any expedite purchase
    for rec in purchase_recs:
        if rec.expedite:
            iid = f"exp-{rec.material}-{world.day}"
            items.append(
                ApprovalItem(
                    item_id=iid,
                    kind="expedite",
                    cost_rm=round(rec.expedite_premium_rm, 2),
                    with_action=(
                        f"Expedite {rec.qty} pcs {rec.material} ({rec.supplier}) arriving Day {rec.arrival_day}; "
                        f"premium RM {rec.expedite_premium_rm:,.2f}, avoids ~RM {rec.penalty_avoided_rm:,.2f} penalty."
                    ),
                    without_action=(
                        f"Orders {', '.join(rec.affected_orders) or 'downstream'} wait for normal supply and accrue late penalties."
                    ),
                    deadline=f"Before Day {world.day} submit",
                )
            )

    # 2. Overtime above daily threshold (RM 360)
    ot = plan.get("overtime", {}) or {}
    ot_cost = sum(int(v) for v in ot.values()) * float(
        world.master.get("overtime", {}).get("cost_per_min", 3.0)
    )
    if ot_cost > cfg.ot_approval_threshold_rm:
        summary = ", ".join(f"{s}:{m}m" for s, m in sorted(ot.items()) if int(m) > 0)
        items.append(
            ApprovalItem(
                item_id=f"ot-day{world.day}",
                kind="overtime",
                cost_rm=round(ot_cost, 2),
                with_action=f"Run overtime ({summary}) costing RM {ot_cost:,.2f} to finish urgent orders earlier.",
                without_action="Avoid RM overtime charge, but near-due orders slip and incur higher late penalties.",
                deadline=f"Before Day {world.day} submit",
            )
        )

    # 3. Large purchase value (> RM 20,000 total today, excluding already flagged expedites)
    total_pu_val = sum(r.purchase_value_rm for r in purchase_recs)
    if total_pu_val > cfg.purchase_approval_threshold_rm:
        h = hashlib.sha1(str(plan.get("purchases", [])).encode()).hexdigest()[:6]
        items.append(
            ApprovalItem(
                item_id=f"po-val-d{world.day}-{h}",
                kind="large_purchase",
                cost_rm=round(total_pu_val, 2),
                with_action=f"Place {len(purchase_recs)} PO(s) totaling RM {total_pu_val:,.2f} cash spend (holding 0.05%/day).",
                without_action="Deferring replenishment risks Day+3..+15 material stockouts and RM 150–1,500/day penalties.",
                deadline=f"Before Day {world.day} submit",
            )
        )

    # 4. Pending / low-confidence facts or unresolved ECNs
    for f in facts:
        if f.superseded_by is not None or f.status == "rejected":
            continue
        if isinstance(f.payload, EcnFact) and (
            f.payload.effective_day is None
            or f.payload.add_qty is None
            or f.payload.add_station is None
        ):
            items.append(
                ApprovalItem(
                    item_id=f"ecn-unres-{f.fact_id}",
                    kind="ecn_unresolved",
                    cost_rm=0.0,
                    with_action=f"Confirm ECN {f.payload.ecn_id or f.payload.product} fields ({f.evidence[:60]}).",
                    without_action="ECN will not alter BOM projection until effective day/qty/station are confirmed.",
                    deadline=f"Day {world.day}",
                )
            )
        elif f.status == "pending" or f.confidence < cfg.fact_confidence_threshold:
            items.append(
                ApprovalItem(
                    item_id=f"fact-review-{f.fact_id}",
                    kind="low_confidence_fact",
                    cost_rm=0.0,
                    with_action=f"Review pending {f.type} fact (conf={f.confidence:.2f}): \"{f.evidence[:70]}\".",
                    without_action="Keep conservative reserve / require manual confirmation before relying fully.",
                    deadline=f"Day {world.day}",
                )
            )

    # 5. Rush order predicted late
    for op in proj.orders.values():
        if op.rush and op.predicted_late_days > 0:
            items.append(
                ApprovalItem(
                    item_id=f"rush-late-{op.order_id}",
                    kind="high_penalty_risk",
                    cost_rm=round(op.penalty_per_day * op.predicted_late_days, 2),
                    with_action=f"Prioritize rush {op.order_id} ({op.product}) with max feasible flow/expedite.",
                    without_action=f"Predicted {op.predicted_late_days}d late (~RM {op.penalty_per_day * op.predicted_late_days:,.0f} penalty).",
                    deadline=f"Due Day {op.due}",
                )
            )

    return items
