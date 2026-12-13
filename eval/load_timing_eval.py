"""Load, burst coalescing, concurrency, and replan latency evaluation (R5, S2, S4)."""
from __future__ import annotations

import asyncio
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient

CAPSTONE_ROOT = Path(__file__).resolve().parent.parent
if str(CAPSTONE_ROOT) not in sys.path:
    sys.path.insert(0, str(CAPSTONE_ROOT))

from eval.run_benchmark import resolve_scenario_path, start_simulator
from planner.config import Settings
from planner.service.app import create_app
from planner.sim_client import SimClient


def _percentile(vals: list[float], pct: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


async def measure_load_and_bursts() -> dict[str, Any]:
    proc, sim_url = start_simulator(
        resolve_scenario_path("practice1.json"),
        mode="auto",
        day_seconds=20.0,
        allow_reset=True,
    )
    results: dict[str, Any] = {}
    try:
        cfg = Settings(
            sim_url=sim_url,
            practice_mode=True,
            llm_provider="mock",
            db_path=":memory:",
        )
        app = create_app(settings=cfg, start_worker=True)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                login = await ac.post(
                    "/login",
                    data={"username": "approver", "password": "approver123"},
                    follow_redirects=False,
                )
                cookies = login.cookies

                # Wait for startup draft
                for _ in range(40):
                    if app.state.worker.latest is not None:
                        break
                    await asyncio.sleep(0.1)

                # Attach three concurrent SSE subscribers on the broadcaster.
                stop_sse = asyncio.Event()

                async def sse_reader(idx: int) -> int:
                    cnt = 0
                    async for chunk in app.state.broadcaster.subscribe():
                        if "draft_updated" in chunk:
                            cnt += 1
                        if stop_sse.is_set():
                            break
                    return cnt

                sub_tasks = [asyncio.create_task(sse_reader(i)) for i in range(3)]
                await asyncio.sleep(0.1)

                # Measure 10 sequential replan cycles + 5-event burst coalescing
                e2e_latencies: list[float] = []
                stage_samples: dict[str, list[float]] = {}

                for trial in range(10):
                    t0 = time.perf_counter()
                    snap = await app.state.worker.replan_now_sync(f"trial-{trial}")
                    dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    e2e_latencies.append(dt_ms)
                    if snap:
                        for stg, val in snap.draft.timings_ms.items():
                            stage_samples.setdefault(stg, []).append(float(val))

                # Send the burst without waiting on replans between messages.
                initial = app.state.worker.latest
                assert initial is not None
                burst_day = initial.draft.day
                injected_texts = {f"S3 minor stop #{i}, 30 min check." for i in range(1, 6)}

                def inject_burst() -> None:
                    with SimClient(settings=cfg) as sim:
                        for text in sorted(injected_texts):
                            sim.inject({
                                "type": "breakdown",
                                "station": "S3",
                                "loss": {str(burst_day): 30},
                                "message": {"text": text, "from": "maint", "channel": "alert"},
                            })

                burst_t0 = time.perf_counter()
                await asyncio.to_thread(inject_burst)
                async with asyncio.timeout(8):
                    while True:
                        latest = app.state.worker.latest
                        if latest is not None and injected_texts <= {
                            m["text"] for m in latest.briefing["inbox"]
                        }:
                            page = await ac.get("/changes")
                            page.raise_for_status()
                            if all(text in page.text for text in injected_texts):
                                break
                        await asyncio.sleep(0.02)
                burst_dt_ms = round((time.perf_counter() - burst_t0) * 1000.0, 2)

                stop_sse.set()
                # Trigger one more publish so SSE readers exit wait_for immediately
                app.state.broadcaster.publish("draft_updated", {"done": True})
                sse_counts = await asyncio.gather(*sub_tasks)

                stage_stats = {
                    stg: {
                        "p50": round(statistics.median(vals), 2),
                        "p95": _percentile(vals, 95),
                        "max": round(max(vals), 2),
                    }
                    for stg, vals in stage_samples.items()
                }
                results = {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "trials": len(e2e_latencies),
                    "concurrent_sse_clients": 3,
                    "sse_events_received_per_client": sse_counts,
                    "end_to_end_ms": {
                        "p50": round(statistics.median(e2e_latencies), 2),
                        "p95": _percentile(e2e_latencies, 95),
                        "max": round(max(e2e_latencies), 2),
                    },
                    "burst_5_events_total_ms": burst_dt_ms,
                    "stage_timings_ms": stage_stats,
                }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()

    out_path = CAPSTONE_ROOT / "eval" / "results" / "load_timing_summary.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return results


if __name__ == "__main__":
    res = asyncio.run(measure_load_and_bursts())
    print(json.dumps(res, indent=2))
