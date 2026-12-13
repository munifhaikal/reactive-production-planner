"""T0 Benchmark harness: spawns factory-sim on a free port and runs baseline or planner clients.

Usage:
  python eval/run_benchmark.py --client baseline --scenarios practice1.json practice2.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CAPSTONE_ROOT = Path(__file__).resolve().parent.parent
if str(CAPSTONE_ROOT) not in sys.path:
    sys.path.insert(0, str(CAPSTONE_ROOT))


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def resolve_scenario_path(scenario_name: str) -> Path:
    p1 = CAPSTONE_ROOT / "factory-sim" / "scenarios" / scenario_name
    if p1.exists():
        return p1
    p2 = CAPSTONE_ROOT / "eval" / "scenarios" / scenario_name
    if p2.exists():
        return p2
    p3 = Path(scenario_name)
    if p3.exists():
        return p3
    raise FileNotFoundError(f"Scenario not found: {scenario_name}")


def wait_for_server(base_url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/briefing", timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError(f"Simulator at {base_url} did not become ready within {timeout}s")


def start_simulator(
    scenario_path: Path,
    mode: str = "manual",
    day_seconds: float = 10.0,
    allow_reset: bool = True,
) -> tuple[subprocess.Popen[str], str]:
    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["PORT"] = str(port)
    env["SCENARIO"] = str(scenario_path)
    env["MODE"] = mode
    env["DAY_SECONDS"] = str(day_seconds)
    env["ALLOW_RESET"] = "1" if allow_reset else "0"
    server_py = CAPSTONE_ROOT / "factory-sim" / "app" / "server.py"
    proc = subprocess.Popen(
        [sys.executable, str(server_py)],
        cwd=str(CAPSTONE_ROOT / "factory-sim"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        wait_for_server(base_url)
    except Exception:
        proc.kill()
        raise
    return proc, base_url


def run_baseline_client(base_url: str) -> dict[str, Any]:
    """Exact replica of factory-sim/baseline_client.py collecting per-day responses and spend."""

    def call(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = urllib.request.Request(
            base_url + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    master = call("/master")
    ST, PR, MT = master["stations"], master["products"], master["materials"]
    day_logs: list[dict[str, Any]] = []
    purchase_spend = 0.0
    timings: list[float] = []

    while True:
        t0 = time.perf_counter()
        b = call("/briefing")
        if b["finished"]:
            break
        cap = {
            s: ST[s]["capacity_min_per_day"]
            * {"UP": 1, "DEGRADED": 0.5, "DOWN": 0}[b["station_status"][s]]
            for s in ST
        }
        stock = dict(b["stock"])
        last = dict(b["last_product_on_station"])
        plan_done = {o["id"]: dict(o["wip"]) for o in b["orders"]}
        runs = []
        for o in sorted(b["orders"], key=lambda o: (o["due"], -o["penalty_per_day"])):
            route = list(PR[o["product"]]["routing_min_per_unit"])
            for i, s in enumerate(route):
                ct = PR[o["product"]]["routing_min_per_unit"][s]
                avail = (
                    math.ceil(o["qty"] * 1.03) - plan_done[o["id"]][s]
                    if i == 0
                    else plan_done[o["id"]][route[i - 1]] - plan_done[o["id"]][s]
                )
                setup = 0 if last[s] == o["product"] else ST[s]["setup_min"]
                capq = int((cap[s] - setup) // ct) if cap[s] > setup else 0
                lines = [l for l in PR[o["product"]]["bom"] if l["station"] == s]
                matq = min([int(stock.get(l["material"], 0) // l["qty"]) for l in lines] or [10**9])
                q = min(avail, capq, matq)
                if q <= 0:
                    continue
                runs.append(dict(order=o["id"], station=s, qty=q))
                cap[s] -= setup + q * ct
                last[s] = o["product"]
                plan_done[o["id"]][s] += q
                for l in lines:
                    stock[l["material"]] -= l["qty"] * q
        need: dict[str, float] = {}
        onorder: dict[str, float] = {}
        for o in b["orders"]:
            first_st = [x for x in PR[o["product"]]["routing_min_per_unit"]][0]
            for l in PR[o["product"]]["bom"]:
                rem = o["qty"] - o["wip"][first_st]
                need[l["material"]] = need.get(l["material"], 0) + max(0, rem) * l["qty"]
        for p in b["purchase_orders"]:
            onorder[p["material"]] = onorder.get(p["material"], 0) + p["qty"]
        buys = []
        for m, n in need.items():
            short = n - b["stock"].get(m, 0) - onorder.get(m, 0)
            if short > 0 and m in MT:
                opt = sorted(MT[m]["supplier_options"], key=lambda x: x["lead_days"])[0]
                buys.append(
                    dict(material=m, supplier=opt["supplier"], qty=int(short * 1.1), expedite=False)
                )
        r = call("/plan?dry_run=0", dict(day=b["day"], runs=runs, purchases=buys))
        dt_ms = (time.perf_counter() - t0) * 1000.0
        timings.append(round(dt_ms, 2))
        for pu in r.get("purchases", []):
            m_info = MT[pu["material"]]
            opt = [o for o in m_info["supplier_options"] if o["supplier"] == pu["supplier"]][0]
            pf = 1.5 if pu["expedite"] else opt["price_factor"]
            purchase_spend += pu["qty"] * m_info["unit_cost"] * pf
        day_logs.append(r)

    report = call("/report")
    return {
        "report": report,
        "day_logs": day_logs,
        "purchase_spend_rm": round(purchase_spend, 2),
        "projected_shortage_days": 0,
        "timings_ms": timings,
        "validation_errors": 0,
        "invalid_runs": sum(
            1 for d in day_logs for r in d.get("runs", []) if r.get("limited_by") == "invalid"
        ),
        "llm_tokens": {"input": 0, "output": 0, "cached": 0},
    }


def run_planner_client(
    base_url: str,
    client_mode: str,
    auto_mode: bool = False,
    day_seconds: float = 4.0,
    practice_mode: bool = True,
) -> dict[str, Any]:
    """Run the Kenari planner engine (Phase 2/4) against the live simulator."""
    from planner.config import Settings
    from planner.events.extractor import MessageExtractor, make_rule_mock_llm_client
    from planner.llm_client import DisabledLLMClient, build_llm_client
    from planner.planning.engine import run_full_scenario
    from planner.sim_client import SimClient
    from planner.state.history import load_history_profiles
    from planner.store import Store

    if client_mode == "planner-live":
        settings = Settings(sim_url=base_url, practice_mode=practice_mode, live_mode=False, db_path=":memory:")
        if settings.llm_provider in ("fallback", "mock"):
            if settings.openai_api_key and not settings.openai_api_key.startswith("your-"):
                settings.llm_provider = "openai"
            elif settings.gemini_api_key and not settings.gemini_api_key.startswith("your-"):
                settings.llm_provider = "gemini"
    else:
        settings = Settings(
            sim_url=base_url,
            practice_mode=practice_mode,
            live_mode=False,
            llm_provider="fallback" if client_mode in ("planner-fallback", "planner-no-msg") else "mock",
            db_path=":memory:",
        )
    use_messages = client_mode != "planner-no-msg"
    use_fallback_only = client_mode == "planner-fallback"

    def _extractor_factory(store: Store) -> MessageExtractor | None:
        if not use_messages:
            return None
        history = load_history_profiles(settings.history_dir)
        if use_fallback_only:
            return MessageExtractor(store=store, settings=settings, history=history, llm_client=DisabledLLMClient())
        if client_mode == "planner-live":
            return MessageExtractor(
                store=store,
                settings=settings,
                history=history,
                llm_client=build_llm_client(settings),
            )
        with SimClient(base_url, settings=settings) as sim:
            master = sim.get_master()
        return MessageExtractor(
            store=store,
            settings=settings,
            history=history,
            llm_client=make_rule_mock_llm_client(master, history),
        )

    return run_full_scenario(
        base_url=base_url,
        settings=settings,
        use_messages=use_messages,
        force_fallback=False,
        auto_mode=auto_mode,
        day_seconds=day_seconds,
        extractor_factory=_extractor_factory,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Kenari Electronics Capstone 3 benchmarks.")
    parser.add_argument(
        "--client",
        default="baseline",
        choices=["baseline", "planner-no-msg", "planner-fallback", "planner-full", "planner-live"],
    )
    parser.add_argument(
        "--scenarios",
        nargs="+",
        default=["practice1.json", "practice2.json"],
    )
    parser.add_argument("--mode", default="manual", choices=["manual", "auto"])
    parser.add_argument("--day-seconds", type=float, default=4.0)
    parser.add_argument("--controls-off", action="store_true", help="Rehearse with practice endpoints disabled.")
    args = parser.parse_args()

    results_dir = CAPSTONE_ROOT / "eval" / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    summary: list[dict[str, Any]] = []

    for scen in args.scenarios:
        scen_path = resolve_scenario_path(scen)
        proc, base_url = start_simulator(
            scen_path,
            mode=args.mode,
            day_seconds=args.day_seconds,
            allow_reset=not args.controls_off,
        )
        try:
            if args.client == "baseline":
                if args.mode == "auto":
                    raise ValueError("Baseline client only supports manual mode.")
                out = run_baseline_client(base_url)
            else:
                out = run_planner_client(
                    base_url,
                    args.client,
                    auto_mode=(args.mode == "auto"),
                    day_seconds=args.day_seconds,
                    practice_mode=not args.controls_off,
                )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

        rep = out["report"]
        scen_stem = Path(scen).stem
        out_path = results_dir / f"{ts}_{args.client}_{scen_stem}.json"
        payload = {
            "timestamp": ts,
            "client": args.client,
            "scenario": scen,
            "mode": args.mode,
            "practice_mode": not args.controls_off,
            **out,
        }
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        kpi = rep["kpi"]
        cost = rep["cost"]
        row = {
            "scenario": scen_stem,
            "client": args.client,
            "total_cost": rep["total_cost"],
            "late_penalty": cost["late_penalty"],
            "overtime": cost["overtime"],
            "expedite": cost["expedite"],
            "holding": cost["holding"],
            "waste": cost["waste"],
            "obsolete": cost["obsolete"],
            "on_time_pct": kpi["on_time_pct"],
            "done": kpi["orders_done"],
            "total": kpi["orders_total"],
            "open_orders": kpi["open_orders"],
            "shortage_events": kpi["shortage_events"],
            "shortage_units": kpi["shortage_units"],
            "purchase_spend_rm": out.get("purchase_spend_rm", 0.0),
            "result_file": str(out_path),
        }
        summary.append(row)
        print(
            f"[{args.client}] {scen_stem}: total_cost=RM {rep['total_cost']:,.2f} | "
            f"late=RM {cost['late_penalty']:,.2f} | ot=RM {cost['overtime']:,.2f} | "
            f"exp=RM {cost['expedite']:,.2f} | hold=RM {cost['holding']:,.2f} | "
            f"on_time={kpi['on_time_pct']}% ({kpi['orders_done']}/{kpi['orders_total']}) | "
            f"shortages={kpi['shortage_events']} ({kpi['shortage_units']} u) | "
            f"llm={out.get('llm_model', 'none')} calls={out.get('llm_calls', 0)} "
            f"fb={out.get('llm_fallbacks', 0)} tok={out.get('llm_tokens', {})}"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
