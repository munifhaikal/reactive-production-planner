"""Tests for planner.sim_client (T1)."""
from __future__ import annotations

import asyncio

import pytest
import httpx

from planner.config import Settings
from planner.sim_client import (
    AsyncSimClient,
    DuplicateSubmissionError,
    SimClient,
    SubmissionAmbiguousError,
    WrongDayError,
)


def test_sim_client_master_briefing_dry_run_and_400(sim_server: str) -> None:
    settings = Settings(sim_url=sim_server, practice_mode=True)
    with SimClient(sim_server, settings=settings) as client:
        master = client.get_master()
        assert "stations" in master
        assert "products" in master
        assert "materials" in master

        b1 = client.get_briefing()
        assert b1["day"] == 1

        # Dry run must leave day unchanged
        dry = client.dry_run({"day": 1, "runs": [], "overtime": {}, "purchases": []})
        assert dry["day"] == 1
        assert client.get_briefing()["day"] == 1

        # Wrong day returns 400 -> WrongDayError
        with pytest.raises(WrongDayError):
            client.submit_plan({"day": 99, "runs": [], "overtime": {}, "purchases": []})

        # Valid submit advances day
        res = client.submit_plan({"day": 1, "runs": [], "overtime": {}, "purchases": []})
        assert res["day"] == 1
        assert client.get_briefing()["day"] == 2


def test_sim_client_auto_mode_409_duplicate_submit(sim_server: str) -> None:
    settings = Settings(sim_url=sim_server, practice_mode=True)
    with SimClient(sim_server, settings=settings) as client:
        client.set_clock(mode="auto", day_seconds=30, paused=False)
        first = client.submit_plan({"day": 1, "runs": [], "overtime": {}, "purchases": []})
        assert first.get("accepted") is True

        with pytest.raises(DuplicateSubmissionError):
            client.submit_plan({"day": 1, "runs": [], "overtime": {}, "purchases": []})


def test_sim_client_practice_mode_guard(sim_server: str) -> None:
    live_settings = Settings(sim_url=sim_server, practice_mode=False, live_mode=True)
    with SimClient(sim_server, settings=live_settings) as client:
        with pytest.raises(PermissionError):
            client.reset("practice2.json")
        with pytest.raises(PermissionError):
            client.inject({"type": "breakdown", "station": "S2", "loss": {"1": 120}})
        with pytest.raises(PermissionError):
            client.set_clock(mode="auto", day_seconds=10)
        with pytest.raises(PermissionError):
            client.skip_day()


def test_live_commit_timeout_after_auto_day_rollover_is_ambiguous(monkeypatch) -> None:
    paths = []

    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/plan":
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json={"clock": {"day": 2, "mode": "auto"}})

    cfg = Settings(practice_mode=False, live_mode=True)
    with SimClient(settings=cfg) as sim:
        with httpx.Client(
            base_url="http://simulator.test", transport=httpx.MockTransport(respond)
        ) as test_client:
            monkeypatch.setattr(sim._client, "post", test_client.post)
            monkeypatch.setattr(sim._client, "get", test_client.get)
            with pytest.raises(SubmissionAmbiguousError):
                sim.submit_plan({"day": 1, "runs": [], "overtime": {}, "purchases": []})
    assert paths == ["/plan", "/briefing"]


@pytest.mark.asyncio
async def test_async_sim_client_sse_receives_hello_and_injected(sim_server: str) -> None:
    settings = Settings(sim_url=sim_server, practice_mode=True)
    stop = asyncio.Event()
    seen: list[str] = []

    async with AsyncSimClient(sim_server, settings=settings) as client:
        async def reader() -> None:
            async for ev in client.iter_events(stop_event=stop):
                seen.append(ev.event)
                if "event_injected" in seen:
                    stop.set()
                    break

        task = asyncio.create_task(reader())
        await asyncio.sleep(0.3)
        await client.inject(
            {
                "type": "breakdown",
                "station": "S2",
                "loss": {"1": 120},
                "message": {"text": "S2 sensor check", "from": "maint", "channel": "alert"},
            }
        )
        await asyncio.wait_for(task, timeout=5.0)
        assert "hello" in seen
        assert "event_injected" in seen
