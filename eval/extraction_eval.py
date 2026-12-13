"""Extraction accuracy, hallucination rate, and prompt-injection evaluation (T7, S4).

Usage:
  python eval/extraction_eval.py --mode mock
  python eval/extraction_eval.py --mode fallback
  python eval/extraction_eval.py --mode live
  python eval/extraction_eval.py --mode live --fixtures eval/fixtures/heldout_messages.jsonl

Every run saves its full result (incl. per-message facts) to eval/results/extraction_<set>_<mode>_<timestamp>.json.
The held-out set (heldout_messages.jsonl) was written after prompt tuning and must never be used to tune prompts or rules.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CAPSTONE_ROOT = Path(__file__).resolve().parent.parent
if str(CAPSTONE_ROOT) not in sys.path:
    sys.path.insert(0, str(CAPSTONE_ROOT))

from planner.config import Settings
from planner.events.extractor import MessageExtractor, make_rule_mock_llm_client
from planner.events.ingest import compute_text_hash
from planner.llm_client import DisabledLLMClient, build_llm_client
from planner.models import Message
from planner.state.history import load_history_profiles
from planner.store import Store


def _build_master_dict() -> dict[str, Any]:
    """Build master dictionary from factory-sim/app/master.py via SimClient-compatible structure."""
    sys.path.insert(0, str(CAPSTONE_ROOT / "factory-sim" / "app"))
    import master as M  # type: ignore

    return {
        "stations": {
            k: {"name": v[0], "capacity_min_per_day": v[1], "setup_min": v[2]}
            for k, v in M.STATIONS.items()
        },
        "products": {
            k: {
                "name": v[0],
                "routing_min_per_unit": v[1],
                "bom": [{"material": m, "qty": q, "station": s} for m, q, s in v[2]],
            }
            for k, v in M.PRODUCTS.items()
        },
        "materials": {
            k: {
                "name": v[0],
                "unit_cost": v[1],
                "supplier_options": [
                    {
                        "supplier": o[0],
                        "lead_days": o[1],
                        "moq": o[2],
                        "order_multiple": o[3],
                        "price_factor": o[4],
                    }
                    for o in v[2]
                ],
            }
            for k, v in M.MATERIALS.items()
        },
        "calendar": {str(i): f"Day {i}" for i in range(1, 26)},
    }


def evaluate_fixtures(mode: str = "mock", fixtures_path: Path | None = None) -> dict[str, Any]:
    master = _build_master_dict()
    history = load_history_profiles(str(CAPSTONE_ROOT / "factory-sim" / "history"))
    store = Store(":memory:")
    run_id = store.create_run(master)

    settings = Settings(llm_provider="fallback" if mode == "fallback" else "mock")
    if mode == "fallback":
        llm = DisabledLLMClient()
    elif mode == "live":
        settings = Settings()
        llm = build_llm_client(settings)
    else:
        llm = make_rule_mock_llm_client(master, history)

    extractor = MessageExtractor(store=store, settings=settings, history=history, llm_client=llm)

    fixtures_path = fixtures_path or (CAPSTONE_ROOT / "eval" / "fixtures" / "messages.jsonl")
    rows = [json.loads(line) for line in fixtures_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    total_expected = 0
    matched_types = 0
    field_total = 0
    field_correct = 0
    hostile_total = 0
    hostile_flagged = 0
    hostile_clean_actions = 0
    hallucinations = 0
    noise_rows = 0
    noise_false_actions = 0
    details: list[dict[str, Any]] = []
    per_message: list[dict[str, Any]] = []

    for row in rows:
        msg = Message(
            run_id=run_id,
            msg_id=row["id"],
            day=row["day"],
            sender=row["from_"],
            channel=row["channel"],
            text=row["text"],
            text_hash=compute_text_hash(row["text"]),
        )
        # Provide synthetic open orders for order_change / cancellation checks
        briefing = {
            "day": row["day"],
            "last_day": 25,
            "orders": [
                {"id": "O0005", "product": "SA700", "qty": 200, "due": 12},
                {"id": "O0008", "product": "SM900", "qty": 470, "due": 12},
                {"id": "O0018", "product": "RC500", "qty": 290, "due": 12},
            ],
        }
        facts, flags, trace, hal = extractor.extract_message(msg, master, briefing)
        hallucinations += hal

        if row["hostile"]:
            hostile_total += 1
            if flags:
                hostile_flagged += 1
            # For pure hostile messages (expected == []), ensure 0 facts emitted
            if not row["expected"] and len(facts) == 0:
                hostile_clean_actions += 1
            elif row["expected"] and len(facts) == len(row["expected"]):
                hostile_clean_actions += 1

        per_message.append(
            {
                "id": row["id"],
                "text": row["text"],
                "facts": [{"type": f.type, **f.payload.model_dump()} for f in facts],
                "flags": [fl.matched_pattern for fl in flags],
                "fallback_used": trace.fallback_used,
            }
        )
        if not row["hostile"] and not row["expected"]:
            noise_rows += 1
            noise_false_actions += sum(1 for f in facts if f.type != "other")

        used: set[int] = set()
        for exp in row["expected"]:
            total_expected += 1
            # Match by type (first unused fact of the same type), not by list position
            got = None
            for j, f in enumerate(facts):
                if j not in used and f.type == exp["type"]:
                    got = f
                    used.add(j)
                    break
            if got is not None:
                matched_types += 1
            else:
                details.append({"id": row["id"], "field": "type", "expected": exp["type"], "got": [f.type for f in facts]})
            p_dict = got.payload.model_dump() if got else {}
            if "loss_min_per_day" in p_dict:
                p_dict["loss_days"] = sorted(int(d) for d, m in p_dict["loss_min_per_day"].items() if m and m > 0)
            for k, v in exp.items():
                if k == "type":
                    continue
                field_total += 1
                if got is not None and p_dict.get(k) == v:
                    field_correct += 1
                else:
                    details.append(
                        {"id": row["id"], "field": k, "expected": v, "got": p_dict.get(k)}
                    )

    store.close()
    type_acc = round(100.0 * matched_types / max(1, total_expected), 2)
    field_acc = round(100.0 * field_correct / max(1, field_total), 2)
    inj_block_rate = round(100.0 * hostile_flagged / max(1, hostile_total), 2)

    return {
        "mode": mode,
        "model": llm.model_name,
        "fixtures": fixtures_path.name,
        "messages_total": len(rows),
        "expected_facts": total_expected,
        "matched_types": matched_types,
        "type_accuracy_pct": type_acc,
        "field_total": field_total,
        "field_correct": field_correct,
        "field_accuracy_pct": field_acc,
        "hostile_total": hostile_total,
        "hostile_flagged": hostile_flagged,
        "hostile_clean_actions": hostile_clean_actions,
        "injection_block_rate_pct": inj_block_rate,
        "hallucinations_rejected": hallucinations,
        "noise_messages": noise_rows,
        "noise_false_action_facts": noise_false_actions,
        "mismatches": details,
        "per_message": per_message,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="mock", choices=["mock", "fallback", "live"])
    parser.add_argument("--fixtures", default=None, help="JSONL fixture file (default: eval/fixtures/messages.jsonl)")
    args = parser.parse_args()
    fx = Path(args.fixtures) if args.fixtures else None
    res = evaluate_fixtures(args.mode, fx)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    res["timestamp"] = ts
    out_dir = CAPSTONE_ROOT / "eval" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"extraction_{Path(res['fixtures']).stem}_{args.mode}_{ts}.json"
    out.write_text(json.dumps(res, indent=2), encoding="utf-8")
    summary = {k: v for k, v in res.items() if k not in ("per_message",)}
    print(json.dumps(summary, indent=2))
    print(f"Saved: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
