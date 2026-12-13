"""Loads and caches historical demand, supplier reliability, and maintenance priors from CSVs."""
from __future__ import annotations

import csv
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ProductDemandProfile:
    product: str
    daily_units: float
    method: str  # "mean_60d" | "weighted_20d"
    mae_60d: float
    mae_20d: float
    lead_days_dist: dict[int, float]
    avg_lead_days: float


@dataclass(frozen=True)
class SupplierProfile:
    supplier: str
    total_orders: int
    late_count: int
    late_rate: float
    mean_slip_days: float
    max_slip_days: int


@dataclass(frozen=True)
class MaintenancePrior:
    station: str
    events: int
    mean_hours: float
    max_hours: float
    default_loss_min: int


@dataclass(frozen=True)
class HistoryProfiles:
    product_demand: dict[str, ProductDemandProfile]
    suppliers: dict[str, SupplierProfile]
    maintenance: dict[str, MaintenancePrior]


def _load_orders_history(path: Path) -> dict[str, ProductDemandProfile]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            rows.append(
                {
                    "day": int(r["order_day"]),
                    "product": r["product"].strip(),
                    "qty": int(r["qty"]),
                    "lead": int(r["requested_lead_days"]),
                }
            )
    if not rows:
        return {}
    min_day = min(r["day"] for r in rows)
    max_day = max(r["day"] for r in rows)
    all_days = list(range(min_day, max_day + 1))
    holdout_start = max_day - 14  # last 15 days held out for estimator selection
    train_days = [d for d in all_days if d < holdout_start]
    holdout_days = [d for d in all_days if d >= holdout_start]

    by_prod_day: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    leads_by_prod: dict[str, Counter[int]] = defaultdict(Counter)
    for r in rows:
        by_prod_day[r["product"]][r["day"]] += r["qty"]
        leads_by_prod[r["product"]][r["lead"]] += 1

    profiles: dict[str, ProductDemandProfile] = {}
    for prod in sorted(by_prod_day):
        day_map = by_prod_day[prod]
        # Evaluate 60-day mean vs 20-day linearly weighted mean on held-out window
        train_vals = [day_map[d] for d in train_days]
        mean_train = sum(train_vals) / max(1, len(train_vals))
        recent_train = [day_map[d] for d in train_days[-20:]]
        weights = list(range(1, len(recent_train) + 1))
        wmean_train = (
            sum(v * w for v, w in zip(recent_train, weights)) / max(1, sum(weights))
        )

        # Rolling cumulative MAE on holdout days (or overall day MAE)
        mae_60 = sum(abs(day_map[d] - mean_train) for d in holdout_days) / max(1, len(holdout_days))
        mae_20 = sum(abs(day_map[d] - wmean_train) for d in holdout_days) / max(1, len(holdout_days))

        full_vals = [day_map[d] for d in all_days]
        mean_full = sum(full_vals) / max(1, len(full_vals))
        recent_full = [day_map[d] for d in all_days[-20:]]
        w_full = list(range(1, len(recent_full) + 1))
        wmean_full = sum(v * w for v, w in zip(recent_full, w_full)) / max(1, sum(w_full))

        if mae_20 < mae_60:
            daily_units = wmean_full
            method = "weighted_20d"
        else:
            daily_units = mean_full
            method = "mean_60d"

        lead_counts = leads_by_prod[prod]
        total_leads = sum(lead_counts.values())
        lead_dist = {k: v / total_leads for k, v in sorted(lead_counts.items())}
        avg_lead = sum(k * v for k, v in lead_counts.items()) / max(1, total_leads)

        profiles[prod] = ProductDemandProfile(
            product=prod,
            daily_units=round(daily_units, 3),
            method=method,
            mae_60d=round(mae_60, 2),
            mae_20d=round(mae_20, 2),
            lead_days_dist=lead_dist,
            avg_lead_days=round(avg_lead, 2),
        )
    return profiles


def _load_supplier_history(path: Path) -> dict[str, SupplierProfile]:
    by_sup: dict[str, list[int]] = defaultdict(list)
    with path.open("r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            slip = max(0, int(r["actual_lead_days"]) - int(r["promised_lead_days"]))
            by_sup[r["supplier"].strip()].append(slip)
    out: dict[str, SupplierProfile] = {}
    for sup, slips in by_sup.items():
        n = len(slips)
        late = sum(1 for s in slips if s > 0)
        out[sup] = SupplierProfile(
            supplier=sup,
            total_orders=n,
            late_count=late,
            late_rate=round(late / max(1, n), 3),
            mean_slip_days=round(sum(slips) / max(1, n), 3),
            max_slip_days=max(slips) if slips else 0,
        )
    return out


def _load_maintenance_history(path: Path) -> dict[str, MaintenancePrior]:
    by_st: dict[str, list[float]] = defaultdict(list)
    with path.open("r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            by_st[r["station"].strip()].append(float(r["downtime_hours"]))
    out: dict[str, MaintenancePrior] = {}
    for st, hrs in by_st.items():
        mean_h = sum(hrs) / max(1, len(hrs))
        out[st] = MaintenancePrior(
            station=st,
            events=len(hrs),
            mean_hours=round(mean_h, 2),
            max_hours=max(hrs),
            default_loss_min=int(round(mean_h * 60)),
        )
    return out


@lru_cache(maxsize=4)
def load_history_profiles(history_dir: str) -> HistoryProfiles:
    base = Path(history_dir)
    return HistoryProfiles(
        product_demand=_load_orders_history(base / "orders_history.csv"),
        suppliers=_load_supplier_history(base / "supplier_history.csv"),
        maintenance=_load_maintenance_history(base / "maintenance_history.csv"),
    )
