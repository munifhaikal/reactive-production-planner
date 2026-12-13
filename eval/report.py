"""Regenerates evaluation summary tables from saved eval/results/*.json files (T11, D6)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CAPSTONE_ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = CAPSTONE_ROOT / "eval" / "results"


def load_latest_results(results_dir: Path = RESULTS_DIR) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Return latest result file per (scenario_stem, client, mode)."""
    latest: dict[tuple[str, str, str], dict[str, Any]] = {}
    for path in sorted(results_dir.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not {"scenario", "client", "report"}.issubset(data):
            continue
        scen = Path(data["scenario"]).stem
        client = data["client"]
        if client == "planner-live" and data.get("llm_calls", 0) <= data.get("llm_fallbacks", 0):
            client = "planner-live (fallback only)"
        key = (scen, client, data.get("mode", "manual"))
        latest[key] = data
    return latest


def format_markdown_table(latest: dict[tuple[str, str, str], dict[str, Any]]) -> str:
    lines = [
        "| Scenario | Client | Mode | Total Cost (RM) | vs Baseline | Late Penalty | Overtime | Expedite | Holding | Waste | Obsolete | On-Time % | Done/Total | Shortages (u) |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    baselines = {
        k[0]: v["report"]["total_cost"]
        for k, v in latest.items()
        if k[1] == "baseline" and k[2] == "manual"
    }
    for (scen, client, mode), data in sorted(latest.items()):
        rep = data["report"]
        c = rep["cost"]
        k = rep["kpi"]
        tot = rep["total_cost"]
        base = baselines.get(scen)
        if base and client != "baseline":
            imp = f"{((base - tot) / base) * 100.0:+.1f}%"
        else:
            imp = "-"
        lines.append(
            f"| {scen} | {client} | {mode} | RM {tot:,.2f} | {imp} | "
            f"RM {c['late_penalty']:,.2f} | RM {c['overtime']:,.2f} | RM {c['expedite']:,.2f} | "
            f"RM {c['holding']:,.2f} | RM {c['waste']:,.2f} | RM {c['obsolete']:,.2f} | "
            f"{k['on_time_pct']}% | {k['orders_done']}/{k['orders_total']} | "
            f"{k['shortage_events']} ({k['shortage_units']} u) |"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    latest = load_latest_results()
    print(format_markdown_table(latest))
