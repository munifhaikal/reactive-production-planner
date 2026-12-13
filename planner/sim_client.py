"""Typed HTTP/SSE adapter for the Kenari Electronics factory simulator (T1).

All planner runtime communication with factory-sim passes through this module.
Practice endpoints (/reset, /clock, /clock/skip, /inject) are strictly gated
by settings.practice_mode.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator

import httpx

from planner.config import Settings, get_settings

logger = logging.getLogger("kenari.sim_client")


class SimulatorError(RuntimeError):
    """Base error for simulator communication failures."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class WrongDayError(SimulatorError):
    """Raised when simulator returns HTTP 400 for mismatched planning day."""


class DuplicateSubmissionError(SimulatorError):
    """Raised when simulator returns HTTP 409 in auto mode."""


class SubmissionAmbiguousError(SimulatorError):
    """Raised when a submit timed out and recovery could not confirm execution."""


@dataclass
class SSEEvent:
    event: str
    data: dict[str, Any]


def _parse_sse_block(lines: list[str]) -> SSEEvent | None:
    event_name = "message"
    data_lines: list[str] = []
    for raw in lines:
        if raw.startswith(":"):
            continue
        if raw.startswith("event:"):
            event_name = raw[6:].strip()
        elif raw.startswith("data:"):
            data_lines.append(raw[5:].strip())
    if not data_lines:
        return None
    raw_data = "\n".join(data_lines)
    try:
        parsed = json.loads(raw_data)
        if not isinstance(parsed, dict):
            parsed = {"value": parsed}
    except json.JSONDecodeError:
        parsed = {"raw": raw_data}
    return SSEEvent(event=event_name, data=parsed)


def _check_practice(settings: Settings, endpoint: str) -> None:
    if not settings.practice_mode or settings.live_mode:
        raise PermissionError(
            f"Practice endpoint {endpoint} is forbidden when practice_mode=False or live_mode=True."
        )


def _raise_for_plan_status(resp: httpx.Response) -> None:
    if resp.status_code == 400:
        detail = resp.text
        raise WrongDayError(f"Simulator rejected plan day (400): {detail}", status_code=400)
    if resp.status_code == 409:
        detail = resp.text
        raise DuplicateSubmissionError(
            f"Plan already submitted today in auto mode (409): {detail}", status_code=409
        )
    if resp.status_code >= 400:
        raise SimulatorError(
            f"Simulator HTTP {resp.status_code}: {resp.text}", status_code=resp.status_code
        )


class SimClient:
    """Synchronous typed client for simulator endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        settings: Settings | None = None,
        timeout: float | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.base_url = (base_url or self.settings.sim_url).rstrip("/")
        self.timeout = timeout if timeout is not None else self.settings.sim_timeout_sec
        self._client = httpx.Client(base_url=self.base_url, timeout=self.timeout)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "SimClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def get_master(self) -> dict[str, Any]:
        resp = self._client.get("/master")
        resp.raise_for_status()
        return dict(resp.json())

    def get_briefing(self) -> dict[str, Any]:
        resp = self._client.get("/briefing")
        resp.raise_for_status()
        return dict(resp.json())

    def get_clock(self) -> dict[str, Any]:
        if not self.settings.practice_mode or self.settings.live_mode:
            return self.get_briefing()["clock"]
        resp = self._client.get("/clock")
        resp.raise_for_status()
        return dict(resp.json())

    def get_report(self) -> dict[str, Any]:
        resp = self._client.get("/report")
        resp.raise_for_status()
        return dict(resp.json())

    def dry_run(self, plan: dict[str, Any]) -> dict[str, Any]:
        if "day" not in plan:
            raise ValueError("Plan payload must include 'day'")
        resp = self._client.post("/plan", params={"dry_run": "1"}, json=plan)
        _raise_for_plan_status(resp)
        return dict(resp.json())

    def submit_plan(self, plan: dict[str, Any]) -> dict[str, Any]:
        """Submit a real plan with timeout recovery (§12)."""
        if "day" not in plan:
            raise ValueError("Plan payload must include 'day'")
        target_day = int(plan["day"])
        try:
            resp = self._client.post("/plan", params={"dry_run": "0"}, json=plan)
            _raise_for_plan_status(resp)
            return dict(resp.json())
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            logger.warning("Submit timeout/transport error on day %s: %s; checking clock/briefing", target_day, exc)
            try:
                clock = self.get_clock()
                if clock.get("mode") == "manual" and int(clock.get("day", 0)) > target_day:
                    return {"recovered": True, "status": "executed", "clock": clock}
                if clock.get("mode") == "auto" and int(clock.get("day", 0)) == target_day and clock.get("plan_submitted_today"):
                    return {"recovered": True, "status": "accepted", "clock": clock}
            except Exception as rec_exc:
                raise SubmissionAmbiguousError(
                    f"Submit failed and recovery check failed: {rec_exc}"
                ) from exc
            raise SubmissionAmbiguousError(
                f"Submit timed out on day {target_day} and simulator did not record submission."
            ) from exc

    # --- Practice-only methods ---
    def reset(self, scenario: str | None = None) -> dict[str, Any]:
        _check_practice(self.settings, "/reset")
        body = {"scenario": scenario} if scenario else {}
        resp = self._client.post("/reset", json=body)
        resp.raise_for_status()
        return dict(resp.json())

    def set_clock(
        self,
        mode: str | None = None,
        day_seconds: float | None = None,
        paused: bool | None = None,
    ) -> dict[str, Any]:
        _check_practice(self.settings, "/clock")
        body: dict[str, Any] = {}
        if mode is not None:
            body["mode"] = mode
        if day_seconds is not None:
            body["day_seconds"] = day_seconds
        if paused is not None:
            body["paused"] = paused
        resp = self._client.post("/clock", json=body)
        resp.raise_for_status()
        return dict(resp.json())

    def skip_day(self) -> dict[str, Any]:
        _check_practice(self.settings, "/clock/skip")
        resp = self._client.post("/clock/skip", json={})
        resp.raise_for_status()
        return dict(resp.json())

    def inject(self, event: dict[str, Any]) -> dict[str, Any]:
        _check_practice(self.settings, "/inject")
        resp = self._client.post("/inject", json=event)
        resp.raise_for_status()
        return dict(resp.json())


class AsyncSimClient:
    """Asynchronous typed client with SSE streaming and reconnect."""

    def __init__(
        self,
        base_url: str | None = None,
        settings: Settings | None = None,
        timeout: float | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.base_url = (base_url or self.settings.sim_url).rstrip("/")
        self.timeout = timeout if timeout is not None else self.settings.sim_timeout_sec
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout)

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "AsyncSimClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def get_master(self) -> dict[str, Any]:
        resp = await self._client.get("/master")
        resp.raise_for_status()
        return dict(resp.json())

    async def get_briefing(self) -> dict[str, Any]:
        resp = await self._client.get("/briefing")
        resp.raise_for_status()
        return dict(resp.json())

    async def get_clock(self) -> dict[str, Any]:
        if not self.settings.practice_mode or self.settings.live_mode:
            return (await self.get_briefing())["clock"]
        resp = await self._client.get("/clock")
        resp.raise_for_status()
        return dict(resp.json())

    async def get_report(self) -> dict[str, Any]:
        resp = await self._client.get("/report")
        resp.raise_for_status()
        return dict(resp.json())

    async def dry_run(self, plan: dict[str, Any]) -> dict[str, Any]:
        if "day" not in plan:
            raise ValueError("Plan payload must include 'day'")
        resp = await self._client.post("/plan", params={"dry_run": "1"}, json=plan)
        _raise_for_plan_status(resp)
        return dict(resp.json())

    async def submit_plan(self, plan: dict[str, Any]) -> dict[str, Any]:
        if "day" not in plan:
            raise ValueError("Plan payload must include 'day'")
        target_day = int(plan["day"])
        try:
            resp = await self._client.post("/plan", params={"dry_run": "0"}, json=plan)
            _raise_for_plan_status(resp)
            return dict(resp.json())
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            logger.warning("Async submit timeout/transport error on day %s: %s", target_day, exc)
            try:
                clock = await self.get_clock()
                if clock.get("mode") == "manual" and int(clock.get("day", 0)) > target_day:
                    return {"recovered": True, "status": "executed", "clock": clock}
                if clock.get("mode") == "auto" and int(clock.get("day", 0)) == target_day and clock.get("plan_submitted_today"):
                    return {"recovered": True, "status": "accepted", "clock": clock}
            except Exception as rec_exc:
                raise SubmissionAmbiguousError(
                    f"Submit failed and recovery check failed: {rec_exc}"
                ) from exc
            raise SubmissionAmbiguousError(
                f"Submit timed out on day {target_day} and simulator did not record submission."
            ) from exc

    async def iter_events(self, stop_event: asyncio.Event | None = None) -> AsyncIterator[SSEEvent]:
        """Iterate simulator SSE events with exponential backoff reconnect."""
        backoff = 0.5
        while stop_event is None or not stop_event.is_set():
            try:
                stream_timeout = httpx.Timeout(connect=self.timeout, read=30.0, write=self.timeout, pool=self.timeout)
                async with httpx.AsyncClient(base_url=self.base_url, timeout=stream_timeout) as stream_client:
                    async with stream_client.stream("GET", "/events/stream") as resp:
                        resp.raise_for_status()
                        backoff = 0.5
                        buf: list[str] = []
                        async for line in resp.aiter_lines():
                            if stop_event is not None and stop_event.is_set():
                                return
                            if line == "":
                                if buf:
                                    ev = _parse_sse_block(buf)
                                    buf.clear()
                                    if ev is not None:
                                        yield ev
                            else:
                                buf.append(line)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("SSE stream dropped (%s); reconnecting in %.1fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 8.0)

    # --- Practice-only methods ---
    async def reset(self, scenario: str | None = None) -> dict[str, Any]:
        _check_practice(self.settings, "/reset")
        body = {"scenario": scenario} if scenario else {}
        resp = await self._client.post("/reset", json=body)
        resp.raise_for_status()
        return dict(resp.json())

    async def set_clock(
        self,
        mode: str | None = None,
        day_seconds: float | None = None,
        paused: bool | None = None,
    ) -> dict[str, Any]:
        _check_practice(self.settings, "/clock")
        body: dict[str, Any] = {}
        if mode is not None:
            body["mode"] = mode
        if day_seconds is not None:
            body["day_seconds"] = day_seconds
        if paused is not None:
            body["paused"] = paused
        resp = await self._client.post("/clock", json=body)
        resp.raise_for_status()
        return dict(resp.json())

    async def skip_day(self) -> dict[str, Any]:
        _check_practice(self.settings, "/clock/skip")
        resp = await self._client.post("/clock/skip", json={})
        resp.raise_for_status()
        return dict(resp.json())

    async def inject(self, event: dict[str, Any]) -> dict[str, Any]:
        _check_practice(self.settings, "/inject")
        resp = await self._client.post("/inject", json=event)
        resp.raise_for_status()
        return dict(resp.json())
