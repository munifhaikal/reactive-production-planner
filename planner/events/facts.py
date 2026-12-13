"""Fact lifecycle: reconciliation with structured snapshot diffs and supersession (T7)."""
from __future__ import annotations

from planner.models import (
    BreakdownFact,
    EcnFact,
    Fact,
    NewOrderFact,
    OrderChangeFact,
    SnapshotDiff,
)
from planner.store import Store


def reconcile_and_supersede_fact(
    store: Store,
    fact: Fact,
    snapshot_diff: SnapshotDiff | None,
) -> None:
    """Link order facts to structured changes and supersede stale station/ECN facts."""
    p = fact.payload

    # 1. Reconcile order-related facts with structured order book so we never double-apply
    if snapshot_diff is not None:
        if isinstance(p, NewOrderFact):
            matched = [
                o["id"]
                for o in snapshot_diff.new_orders
                if o["product"] == p.product and o["qty"] == p.qty and o["due"] == p.due
            ]
            if matched:
                fact.reconciled_with = matched[0]
        elif isinstance(p, OrderChangeFact):
            if p.cancel and p.order_id in snapshot_diff.cancelled_orders:
                fact.reconciled_with = p.order_id
            elif any(c["id"] == p.order_id for c in snapshot_diff.changed_orders):
                fact.reconciled_with = p.order_id

    # 2. Supersede earlier active facts when a conflicting follow-up or repair update arrives
    existing = store.list_facts(fact.run_id)
    if isinstance(p, BreakdownFact) and not p.retrospective:
        for old in existing:
            if old.fact_id == fact.fact_id or old.superseded_by is not None:
                continue
            if isinstance(old.payload, BreakdownFact) and not old.payload.retrospective:
                if old.payload.station == p.station:
                    # Conflicting update (e.g. "fixed early") or new breakdown estimate for same station
                    if p.already_fixed or fact.type == "repair_update" or old.day <= fact.day:
                        old.superseded_by = fact.fact_id
                        old.status = "superseded"
                        store.save_fact(old)

    elif isinstance(p, EcnFact) and p.ecn_id:
        for old in existing:
            if old.fact_id == fact.fact_id or old.superseded_by is not None:
                continue
            if isinstance(old.payload, EcnFact) and old.payload.ecn_id == p.ecn_id:
                old.superseded_by = fact.fact_id
                old.status = "superseded"
                store.save_fact(old)
