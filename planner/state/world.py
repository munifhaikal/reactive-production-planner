"""Working world state assembled from /master, /briefing, active facts, and history (T4)."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from planner.models import (
    BreakdownFact,
    EcnFact,
    Fact,
    PoEta,
    QualityHoldFact,
    SupplierDelayFact,
    YieldDropFact,
)
from planner.state.history import HistoryProfiles


@dataclass
class WorldState:
    run_id: str
    day: int
    last_day: int
    master: dict[str, Any]
    briefing: dict[str, Any]
    history: HistoryProfiles
    facts: list[Fact] = field(default_factory=list)

    # Derived structures populated in __post_init__
    station_order: list[str] = field(default_factory=list)
    po_etas: dict[str, PoEta] = field(default_factory=dict)
    loss_min: dict[tuple[str, int], int] = field(default_factory=dict)
    risk_loss_min: dict[tuple[str, int], int] = field(default_factory=dict)
    confirmed_down_stations: set[str] = field(default_factory=set)
    holds_by_mat_day: dict[tuple[str, int], int] = field(default_factory=dict)
    yield_facts: list[YieldDropFact] = field(default_factory=list)
    ecn_facts: list[EcnFact] = field(default_factory=list)
    degraded_without_fact: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.station_order = sorted(self.master.get("stations", {}).keys())
        active_facts = [
            f
            for f in self.facts
            if f.status in ("confirmed", "pending") and f.superseded_by is None
        ]

        # 1. PO ETAs: start with promised_arrival, apply supplier delays in order
        delay_facts = [
            f for f in active_facts if isinstance(f.payload, SupplierDelayFact)
        ]
        for po in self.briefing.get("purchase_orders", []):
            pid = po["id"]
            est = int(po["promised_arrival"])
            ordered_day = int(po.get("ordered_day", 0))
            applied: list[str] = []
            for df in delay_facts:
                dp: SupplierDelayFact = df.payload  # type: ignore[assignment]
                # Delay applies only if PO was already open at announcement day
                # sim.py:88–92 applies the delay at announcement, before that day's purchases.
                if ordered_day >= df.day:
                    continue
                if po["supplier"] != dp.supplier:
                    continue
                upper = dp.arrival_to if dp.arrival_to is not None else 10**9
                if dp.arrival_from <= est <= upper:
                    est += dp.delay_days
                    applied.append(df.fact_id)

            risk_buf = 0.0
            sup_prof = self.history.suppliers.get(po["supplier"])
            if sup_prof and po["supplier"] == "PACIFIC-ASIA":
                risk_buf = round(sup_prof.mean_slip_days, 1)

            self.po_etas[pid] = PoEta(
                po_id=pid,
                material=po["material"],
                supplier=po["supplier"],
                qty=int(po["qty"]),
                ordered_day=ordered_day,
                promised_day=int(po["promised_arrival"]),
                estimated_day=est,
                applied_delay_fact_ids=applied,
                risk_buffer_days=risk_buf,
            )

        # 2. Breakdown losses & today's station_status
        breakdown_facts = [
            f for f in active_facts if isinstance(f.payload, BreakdownFact)
        ]
        # Keep the latest non-retrospective breakdown per station if superseded isn't set
        for bf in breakdown_facts:
            bp: BreakdownFact = bf.payload  # type: ignore[assignment]
            if bp.retrospective or bp.already_fixed:
                continue
            for d_key, mins in bp.loss_min_per_day.items():
                d_int = int(d_key)
                self.loss_min[(bp.station, d_int)] = max(
                    self.loss_min.get((bp.station, d_int), 0), int(mins)
                )
            # If approximate duration ("about N days"), reserve half-day risk on day after end
            if bp.loss_range_days is not None and bp.loss_min_per_day:
                max_d = max(int(k) for k in bp.loss_min_per_day)
                base_cap = int(self.master["stations"][bp.station]["capacity_min_per_day"])
                self.risk_loss_min[(bp.station, max_d + 1)] = max(
                    self.risk_loss_min.get((bp.station, max_d + 1), 0),
                    base_cap // 2,
                )

        # Reconcile today's briefing.station_status
        st_status = self.briefing.get("station_status", {})
        for s, st_info in self.master.get("stations", {}).items():
            base_cap = int(st_info["capacity_min_per_day"])
            today_st = st_status.get(s, "UP")
            if today_st == "DOWN":
                self.loss_min[(s, self.day)] = base_cap
                self.confirmed_down_stations.add(s)
            elif today_st == "DEGRADED":
                if self.loss_min.get((s, self.day), 0) <= 0:
                    self.loss_min[(s, self.day)] = base_cap // 2
                    self.degraded_without_fact.append(s)
            if self.loss_min.get((s, self.day), 0) >= base_cap:
                self.confirmed_down_stations.add(s)

        # 3. Quality holds (only today or future; past holds already subtracted in briefing.stock)
        for f in active_facts:
            if isinstance(f.payload, QualityHoldFact):
                hp = f.payload
                if hp.day >= self.day:
                    key = (hp.material, hp.day)
                    self.holds_by_mat_day[key] = self.holds_by_mat_day.get(key, 0) + hp.qty

        # 4. ECNs and Yield drops
        for f in active_facts:
            if isinstance(f.payload, EcnFact):
                if f.payload.effective_day is not None:
                    self.ecn_facts.append(f.payload)
            elif isinstance(f.payload, YieldDropFact):
                self.yield_facts.append(f.payload)
        self.ecn_facts.sort(key=lambda e: int(e.effective_day or 9999))

    def effective_bom(self, product: str, day: int) -> list[tuple[str, float, str]]:
        """Mirror sim.py:55-61 using confirmed/active ECN facts."""
        prod = self.master["products"][product]
        lines: list[list[Any]] = [
            [l["material"], float(l["qty"]), l["station"]] for l in prod["bom"]
        ]
        for e in self.ecn_facts:
            if e.product == product and e.effective_day is not None and day >= e.effective_day:
                lines = [l for l in lines if l[0] != e.remove_material]
                if e.add_qty is not None and e.add_station is not None:
                    lines.append([e.add_material, float(e.add_qty), e.add_station])
        return [(str(m), float(q), str(s)) for m, q, s in lines]

    def station_base_capacity(self, station: str) -> int:
        return int(self.master["stations"][station]["capacity_min_per_day"])

    def station_setup_min(self, station: str) -> int:
        return int(self.master["stations"][station]["setup_min"])

    def station_capacity(self, station: str, day: int, overtime: int = 0, include_risk: bool = False) -> int:
        base = self.station_base_capacity(station)
        loss = self.loss_min.get((station, day), 0)
        if include_risk:
            loss = max(loss, self.risk_loss_min.get((station, day), 0))
        return max(0, base + overtime - loss)

    def is_confirmed_down(self, station: str, day: int | None = None) -> bool:
        d = self.day if day is None else day
        if d == self.day and station in self.confirmed_down_stations:
            return True
        return self.loss_min.get((station, d), 0) >= self.station_base_capacity(station)

    def scrap_rate(self, station: str, product: str, day: int) -> float:
        base = 0.01 if station == "S5" else 0.005
        for y in self.yield_facts:
            if y.station == station and day in y.days and y.product in (None, product):
                base = max(base, float(y.scrap))
        return base

    def route_stations(self, product: str) -> list[str]:
        return list(self.master["products"][product]["routing_min_per_unit"].keys())

    def cycle_time(self, product: str, station: str) -> float:
        return float(self.master["products"][product]["routing_min_per_unit"][station])

    def material_unit_cost(self, material: str) -> float:
        return float(self.master["materials"][material]["unit_cost"])

    def supplier_options(self, material: str) -> list[dict[str, Any]]:
        return list(self.master["materials"][material]["supplier_options"])

    def active_materials_on_day(self, day: int) -> set[str]:
        used: set[str] = set()
        for prod in self.master["products"]:
            for m, _, _ in self.effective_bom(prod, day):
                used.add(m)
        return used

    def stock_after_arrivals_and_holds(self, day: int | None = None) -> dict[str, float]:
        """Stock available on `day` (default today) after arrivals <= day and holds on day."""
        d = self.day if day is None else day
        stock: dict[str, float] = {k: float(v) for k, v in self.briefing.get("stock", {}).items()}
        for po in self.po_etas.values():
            if po.estimated_day <= d:
                stock[po.material] = stock.get(po.material, 0.0) + po.qty
        hold_qty = {m: q for (m, hd), q in self.holds_by_mat_day.items() if hd == d}
        for m, q in hold_qty.items():
            cur = stock.get(m, 0.0)
            stock[m] = max(0.0, cur - min(float(q), cur))
        return stock

    def target_input_per_stage(self, order: dict[str, Any], day: int | None = None) -> dict[str, int]:
        """Backwards scrap-adjusted target inputs per station, capped at ceil(1.15 * qty) at stage 0."""
        d = self.day if day is None else day
        prod = order["product"]
        qty = int(order["qty"])
        route = self.route_stations(prod)
        req: dict[str, int] = {}
        needed = float(qty)
        for i in range(len(route) - 1, -1, -1):
            st = route[i]
            sc = self.scrap_rate(st, prod, d)
            # Slight safety buffer (+1% or +1 unit for multi-stage) to avoid finishing 1-2 units short
            in_qty = math.ceil(needed / max(0.05, 1.0 - sc))
            if i == len(route) - 1 and len(route) >= 3:
                in_qty += 1
            req[st] = in_qty
            needed = float(in_qty)
        max_first = math.ceil(qty * 1.15)
        if route:
            req[route[0]] = min(req[route[0]], max_first)
        return req
