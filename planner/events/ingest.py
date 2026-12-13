"""Snapshot diffing, message persistence/dedupe, and simulator reset detection (T2)."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from planner.models import Message, SnapshotDiff
from planner.store import Store


def compute_briefing_hash(briefing: dict[str, Any]) -> str:
    """Deterministic hash of the planner-relevant fields in a briefing."""
    relevant = {
        "day": briefing.get("day"),
        "last_day": briefing.get("last_day"),
        "finished": briefing.get("finished"),
        "orders": briefing.get("orders", []),
        "stock": briefing.get("stock", {}),
        "purchase_orders": briefing.get("purchase_orders", []),
        "station_status": briefing.get("station_status", {}),
        "last_product_on_station": briefing.get("last_product_on_station", {}),
        "inbox": briefing.get("inbox", []),
    }
    raw = json.dumps(relevant, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_text_hash(text: str) -> str:
    normalized = " ".join(text.strip().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _detect_cancellation_from_inbox(order_id: str, inbox: list[dict[str, Any]]) -> bool:
    pat = re.compile(rf"\b{re.escape(order_id)}\b.*\b(cancel|cancelled|canceled|batal)\b", re.IGNORECASE)
    pat_rev = re.compile(rf"\b(cancel|cancelled|canceled|batal)\b.*\b{re.escape(order_id)}\b", re.IGNORECASE)
    for m in inbox:
        txt = m.get("text", "")
        if pat.search(txt) or pat_rev.search(txt):
            return True
    return False


def diff_briefings(
    run_id: str,
    prev: dict[str, Any] | None,
    curr: dict[str, Any],
    master: dict[str, Any],
) -> SnapshotDiff:
    """Compare previous briefing and current briefing to surface structured changes."""
    day = int(curr.get("day", 1))
    if prev is None:
        return SnapshotDiff(
            run_id=run_id,
            day=day,
            new_orders=list(curr.get("orders", [])),
            new_pos=list(curr.get("purchase_orders", [])),
        )

    prev_orders = {o["id"]: o for o in prev.get("orders", [])}
    curr_orders = {o["id"]: o for o in curr.get("orders", [])}

    new_orders = [o for oid, o in curr_orders.items() if oid not in prev_orders]
    changed_orders: list[dict[str, Any]] = []
    for oid, o in curr_orders.items():
        if oid in prev_orders:
            po = prev_orders[oid]
            if o.get("qty") != po.get("qty") or o.get("due") != po.get("due"):
                changed_orders.append(
                    {
                        "id": oid,
                        "product": o.get("product"),
                        "old_qty": po.get("qty"),
                        "new_qty": o.get("qty"),
                        "old_due": po.get("due"),
                        "new_due": o.get("due"),
                    }
                )

    completed_orders: list[str] = []
    cancelled_orders: list[str] = []
    products = master.get("products", {})
    inbox = curr.get("inbox", [])
    for oid, po in prev_orders.items():
        if oid not in curr_orders:
            route = list(products.get(po["product"], {}).get("routing_min_per_unit", {}).keys())
            last_st = route[-1] if route else None
            last_wip = po.get("wip", {}).get(last_st, 0) if last_st else 0
            # If near completion or not mentioned as cancelled, mark completed unless inbox mentions cancel
            if _detect_cancellation_from_inbox(oid, inbox):
                cancelled_orders.append(oid)
            elif last_st and last_wip >= po["qty"]:
                completed_orders.append(oid)
            else:
                # Could have finished last day via same-day flow; check if inbox mentions cancellation
                # Otherwise assume completed unless explicitly cancelled or wiped out
                completed_orders.append(oid)

    prev_pos = {p["id"]: p for p in prev.get("purchase_orders", [])}
    curr_pos = {p["id"]: p for p in curr.get("purchase_orders", [])}
    new_pos = [p for pid, p in curr_pos.items() if pid not in prev_pos]
    received_pos = [p for pid, p in prev_pos.items() if pid not in curr_pos]

    prev_st = prev.get("station_status", {})
    curr_st = curr.get("station_status", {})
    station_changes = {
        s: {"old": prev_st.get(s, "UP"), "new": curr_st.get(s, "UP")}
        for s in curr_st
        if prev_st.get(s) != curr_st.get(s)
    }

    prev_stock = prev.get("stock", {})
    curr_stock = curr.get("stock", {})
    all_mats = set(prev_stock) | set(curr_stock)
    stock_deltas = {
        m: round(float(curr_stock.get(m, 0)) - float(prev_stock.get(m, 0)), 4)
        for m in sorted(all_mats)
        if abs(float(curr_stock.get(m, 0)) - float(prev_stock.get(m, 0))) > 1e-6
    }

    return SnapshotDiff(
        run_id=run_id,
        day=day,
        new_orders=new_orders,
        changed_orders=changed_orders,
        completed_orders=completed_orders,
        cancelled_orders=cancelled_orders,
        new_pos=new_pos,
        received_pos=received_pos,
        station_changes=station_changes,
        stock_deltas=stock_deltas,
    )


class IngestResult:
    def __init__(
        self,
        run_id: str,
        reset_detected: bool,
        master: dict[str, Any],
        briefing: dict[str, Any],
        briefing_hash: str,
        new_messages: list[Message],
        snapshot_diff: SnapshotDiff | None,
    ) -> None:
        self.run_id = run_id
        self.reset_detected = reset_detected
        self.master = master
        self.briefing = briefing
        self.briefing_hash = briefing_hash
        self.new_messages = new_messages
        self.snapshot_diff = snapshot_diff


def ingest_briefing(
    store: Store,
    briefing: dict[str, Any],
    master_fetcher: Any,
    force_reset: bool = False,
) -> IngestResult:
    """Persist briefing, detect simulator resets, dedupe/save messages, and compute snapshot diff."""
    active = store.get_active_run()
    curr_day = int(briefing.get("day", 1))
    prev_record = store.get_latest_briefing(active["run_id"]) if active else None
    prev_briefing = prev_record["briefing"] if prev_record else None

    reset_detected = force_reset or active is None
    if not reset_detected and prev_briefing is not None:
        prev_day = int(prev_briefing.get("day", 1))
        if curr_day < prev_day:
            reset_detected = True
        elif curr_day == 1 and prev_day == 1:
            # Check if initial POs or orders changed completely (e.g. reset to another scenario on Day 1)
            prev_oids = {o["id"] for o in prev_briefing.get("orders", [])}
            curr_oids = {o["id"] for o in briefing.get("orders", [])}
            prev_pids = {p["id"] for p in prev_briefing.get("purchase_orders", [])}
            curr_pids = {p["id"] for p in briefing.get("purchase_orders", [])}
            if prev_oids and curr_oids and not (prev_oids & curr_oids):
                reset_detected = True
            elif len(prev_pids) != len(curr_pids) and curr_day == 1 and prev_pids != curr_pids:
                # Only treat as reset if POs shrank or changed initial set without submission
                if not store.get_submission(active["run_id"], 1):
                    # Could be injected event? Inject only adds orders/events, never removes POs
                    if prev_pids - curr_pids:
                        reset_detected = True

    if reset_detected:
        master = master_fetcher()
        run_id = store.create_run(master)
        prev_briefing = None
    else:
        assert active is not None
        run_id = active["run_id"]
        master = active["master"]

    b_hash = compute_briefing_hash(briefing)
    changed = prev_record is None or reset_detected or prev_record["briefing_hash"] != b_hash
    if changed:
        store.save_briefing(run_id, curr_day, b_hash, briefing)

    msgs: list[Message] = []
    for raw in briefing.get("inbox", []):
        txt = raw.get("text", "")
        msgs.append(
            Message(
                run_id=run_id,
                msg_id=raw["id"],
                day=int(raw.get("day", curr_day)),
                sender=raw.get("from_", "unknown"),
                channel=raw.get("channel", "unknown"),
                text=txt,
                text_hash=compute_text_hash(txt),
            )
        )
    new_messages = store.save_messages(msgs)

    s_diff: SnapshotDiff | None = None
    if changed and (prev_briefing is None or prev_briefing.get("day") != curr_day or new_messages or prev_record["briefing_hash"] != b_hash):
        s_diff = diff_briefings(run_id, prev_briefing, briefing, master)
        if prev_briefing is None or (
            s_diff.new_orders
            or s_diff.changed_orders
            or s_diff.completed_orders
            or s_diff.cancelled_orders
            or s_diff.new_pos
            or s_diff.received_pos
            or s_diff.station_changes
        ):
            store.save_snapshot_diff(s_diff)

    return IngestResult(
        run_id=run_id,
        reset_detected=reset_detected,
        master=master,
        briefing=briefing,
        briefing_hash=b_hash,
        new_messages=new_messages,
        snapshot_diff=s_diff,
    )
