"""Single-queue coalescing replan worker, SSE listener, and auto-mode cutoff submitter (T8, R5, S2)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from planner.config import Settings
from planner.events.extractor import MessageExtractor, make_rule_mock_llm_client
from planner.events.ingest import IngestResult, compute_briefing_hash, ingest_briefing
from planner.llm_client import DisabledLLMClient, build_llm_client
from planner.models import PlanDraft, Submission
from planner.planning.engine import build_draft_for_ingest, compute_input_revision, preview_next_day
from planner.planning.fallback import build_fallback_plan
from planner.planning.projection import ProjectionResult
from planner.planning.purchasing import PurchaseRecommendation
from planner.planning.validator import limited_runs, validate_plan
from planner.sim_client import AsyncSimClient, DuplicateSubmissionError, SimClient, SubmissionAmbiguousError
from planner.state.history import HistoryProfiles, load_history_profiles
from planner.state.world import WorldState
from planner.store import Store
from planner.service.sse import SSEBroadcaster

logger = logging.getLogger("kenari.worker")


@dataclass
class LiveSnapshot:
    run_id: str
    master: dict[str, Any]
    briefing: dict[str, Any]
    clock: dict[str, Any]
    world: WorldState
    proj: ProjectionResult
    purchase_recs: list[PurchaseRecommendation]
    draft: PlanDraft
    tomorrow: dict[str, Any] | None = None
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class PlannerWorker:
    """Coalescing background worker per simulator connection."""

    def __init__(
        self,
        store: Store,
        settings: Settings,
        broadcaster: SSEBroadcaster,
        llm_client: Any = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.broadcaster = broadcaster
        self.history: HistoryProfiles = load_history_profiles(settings.history_dir)
        self._custom_llm = llm_client
        self._extractor: MessageExtractor | None = None

        self._trigger_event = asyncio.Event()
        self._pending_triggers: list[str] = []
        self._force_reset_next = False
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[Any]] = []
        self._submit_lock = asyncio.Lock()
        self._replan_lock = asyncio.Lock()
        self.latest: LiveSnapshot | None = None
        self.last_error: str | None = None

    def _get_extractor(self, master: dict[str, Any]) -> MessageExtractor:
        if self._extractor is not None:
            return self._extractor
        if self._custom_llm is not None:
            llm = self._custom_llm
        elif self.settings.llm_provider == "mock":
            llm = make_rule_mock_llm_client(master, self.history)
        elif self.settings.llm_provider == "fallback":
            llm = DisabledLLMClient()
        else:
            llm = build_llm_client(self.settings)
        self._extractor = MessageExtractor(
            store=self.store,
            settings=self.settings,
            history=self.history,
            llm_client=llm,
        )
        return self._extractor

    def start(self) -> None:
        self._stop.clear()
        self._tasks = [
            asyncio.create_task(self._replan_loop(), name="replan_loop"),
            asyncio.create_task(self._sim_sse_loop(), name="sim_sse_loop"),
            asyncio.create_task(self._clock_poll_loop(), name="clock_poll_loop"),
        ]
        self.request_replan("startup")

    async def stop(self) -> None:
        self._stop.set()
        self._trigger_event.set()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def request_replan(self, reason: str = "manual", force_reset: bool = False) -> None:
        self._pending_triggers.append(reason)
        if force_reset:
            self._force_reset_next = True
        self._trigger_event.set()

    async def replan_now_sync(self, reason: str = "manual", force_reset: bool = False) -> LiveSnapshot | None:
        """Run one coalesced replan immediately (used by API /api/replan and tests)."""
        self._pending_triggers.append(reason)
        if force_reset:
            self._force_reset_next = True
        return await self._execute_replan()

    async def _execute_replan(self) -> LiveSnapshot | None:
        async with self._replan_lock:
            triggers = list(dict.fromkeys(self._pending_triggers))
            self._pending_triggers.clear()
            force_reset = self._force_reset_next
            self._force_reset_next = False

            def _sync_work() -> LiveSnapshot | None:
                with SimClient(self.settings.sim_url, settings=self.settings) as sim:
                    t_fetch0 = time.perf_counter()
                    briefing = sim.get_briefing()
                    fetch_ms = round((time.perf_counter() - t_fetch0) * 1000.0, 2)
                    clock = briefing.get("clock") or sim.get_clock()

                    if briefing.get("finished"):
                        if self.latest is not None:
                            self.latest.briefing = briefing
                            self.latest.clock = clock
                            self.latest.fetched_at = datetime.now(timezone.utc)
                        return self.latest

                    ing: IngestResult = ingest_briefing(
                        self.store, briefing, sim.get_master, force_reset=force_reset
                    )
                    ext = self._get_extractor(ing.master)
                    draft, world, proj, recs = build_draft_for_ingest(
                        store=self.store,
                        sim=sim,
                        ingest=ing,
                        settings=self.settings,
                        history=self.history,
                        use_messages=True,
                        force_fallback=False,
                        extractor=ext,
                        triggers=triggers,
                        run_dry_preview=True,
                    )
                    draft.timings_ms["fetch"] = fetch_ms
                    # Persist updated timings with fetch included
                    self.store.save_draft(draft)
                    return LiveSnapshot(
                        run_id=ing.run_id,
                        master=ing.master,
                        briefing=briefing,
                        clock=clock,
                        world=world,
                        proj=proj,
                        purchase_recs=recs,
                        draft=draft,
                        tomorrow=preview_next_day(world, draft.payload),
                    )

            try:
                snap = await asyncio.wait_for(
                    asyncio.to_thread(_sync_work),
                    timeout=self.settings.replan_budget_sec,
                )
                if snap is not None:
                    self.latest = snap
                    self.last_error = None
                    self.broadcaster.publish(
                        "draft_updated",
                        {
                            "run_id": snap.run_id,
                            "day": snap.draft.day,
                            "version": snap.draft.version,
                            "draft_id": snap.draft.draft_id,
                            "status": snap.draft.status,
                            "timings_ms": snap.draft.timings_ms,
                        },
                    )
                return snap
            except asyncio.TimeoutError:
                self.last_error = f"Replan exceeded {self.settings.replan_budget_sec}s budget; fallback ready"
                logger.error(self.last_error)
                return self.latest
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("Replan cycle error: %s", exc)
                return self.latest

    async def _replan_loop(self) -> None:
        while not self._stop.is_set():
            await self._trigger_event.wait()
            self._trigger_event.clear()
            if self._stop.is_set():
                break
            # Small 60ms coalescing window so bursts of events collapse into one build
            await asyncio.sleep(0.06)
            await self._execute_replan()

    async def _sim_sse_loop(self) -> None:
        async with AsyncSimClient(self.settings.sim_url, settings=self.settings) as client:
            try:
                async for ev in client.iter_events(stop_event=self._stop):
                    if self._stop.is_set():
                        break
                    if ev.event == "reset":
                        self.request_replan("sim_reset", force_reset=True)
                    elif ev.event in ("day_started", "event_injected", "clock", "hello"):
                        self.request_replan(f"sse:{ev.event}")
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning("Sim SSE loop exited: %s", exc)

    async def _clock_poll_loop(self) -> None:
        """Safety-net poll every 1.0-5.0s for clock updates, missed SSE, and auto-mode cutoff."""
        while not self._stop.is_set():
            try:
                clock = await asyncio.to_thread(self._fetch_clock_sync)
                if clock is not None:
                    if self.latest is not None:
                        self.latest.clock = clock
                        if int(clock.get("day", 0)) != int(self.latest.briefing.get("day", 0)) and not clock.get("finished"):
                            self.request_replan("clock_day_changed")
                    else:
                        self.request_replan("clock_init")

                    self.broadcaster.publish("clock_update", clock)

                    # Auto-mode cutoff check
                    if (
                        clock.get("mode") == "auto"
                        and not clock.get("paused")
                        and not clock.get("finished")
                        and not clock.get("plan_submitted_today")
                    ):
                        day_sec = float(clock.get("day_seconds", 1800))
                        left = clock.get("seconds_left_in_day")
                        buf = max(
                            self.settings.auto_cutoff_min_sec,
                            self.settings.auto_cutoff_pct * day_sec,
                        )
                        if left is not None and float(left) <= buf:
                            await self._auto_submit_cutoff(int(clock["day"]))
                sleep_s = 1.0 if (clock and clock.get("mode") == "auto") else 4.0
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug("Clock poll error: %s", exc)
                sleep_s = 3.0
            await asyncio.sleep(sleep_s)

    def _fetch_clock_sync(self) -> dict[str, Any] | None:
        try:
            with SimClient(self.settings.sim_url, settings=self.settings) as sim:
                return sim.get_clock()
        except Exception:
            return None

    async def submit_draft(
        self,
        draft_id: str,
        actor: str = "approver",
        auto_fallback_if_unapproved: bool = False,
    ) -> dict[str, Any]:
        """Atomically submit a draft (checking clock, freshness, DB lock, and approvals)."""
        async with self._submit_lock:
            draft = self.store.get_draft(draft_id)
            if draft is None:
                raise ValueError(f"Draft not found: {draft_id}")
            if draft.status == "superseded":
                raise ValueError("Draft is superseded; submit the latest draft instead.")
            if self.latest is None or self.latest.draft.draft_id != draft_id:
                raise ValueError("Draft is no longer current; replan before submitting.")
            world = self.latest.world

            def _do_submit() -> dict[str, Any]:
                with SimClient(self.settings.sim_url, settings=self.settings) as sim:
                    briefing = sim.get_briefing()
                    clock = briefing["clock"]
                    cur_day = int(briefing["day"])
                    if cur_day != draft.day:
                        raise ValueError(
                            f"Stale draft for Day {draft.day}; simulator is on Day {cur_day}"
                        )
                    if clock.get("mode") == "auto" and clock.get("plan_submitted_today"):
                        raise DuplicateSubmissionError("Simulator already has a submission for today")

                    # Read fresh data even when the notification worker is still processing the event.
                    cur_rev = compute_input_revision(
                        compute_briefing_hash(briefing), self.store.list_facts(draft.run_id)
                    )
                    if cur_rev != draft.input_revision:
                        raise ValueError("Draft input_revision is stale; replan before submitting.")

                    payload_to_send = draft.payload
                    used_fallback = bool(draft.approvals_needed) and draft.status != "approved"
                    if used_fallback:
                        if not auto_fallback_if_unapproved:
                            raise PermissionError("Pending approvals must be approved before submit.")
                        # Today's production can proceed without taking unapproved spending actions.
                        payload_to_send = build_fallback_plan(world)

                    validation = validate_plan(world, payload_to_send, settings=self.settings)
                    if used_fallback and validation.predicted_sim["predicted_costs"]["purchase_value"] > self.settings.purchase_approval_threshold_rm:
                        payload_to_send = {**payload_to_send, "purchases": []}
                        validation = validate_plan(world, payload_to_send, settings=self.settings)
                    if not validation.is_valid or validation.sanitized_plan != payload_to_send:
                        raise ValueError("Plan failed final local validation; replan before submitting.")
                    preview = sim.dry_run(payload_to_send)
                    if limited_runs(preview) or preview.get("warnings"):
                        raise ValueError("Plan no longer matches the simulator preview; replan before submitting.")
                    if compute_briefing_hash(sim.get_briefing()) != compute_briefing_hash(briefing):
                        raise ValueError("The briefing changed during validation; replan before submitting.")

                    sha = hashlib.sha256(
                        json.dumps(payload_to_send, sort_keys=True).encode("utf-8")
                    ).hexdigest()
                    sub = Submission(
                        run_id=draft.run_id,
                        day=draft.day,
                        draft_id=draft.draft_id,
                        payload_sha256=sha,
                        status="sent",
                    )
                    if not self.store.acquire_submission_lock(sub):
                        raise DuplicateSubmissionError(
                            f"Submission lock already held for {draft.run_id} Day {draft.day}"
                        )
                    try:
                        res = sim.submit_plan(payload_to_send)
                    except DuplicateSubmissionError:
                        self.store.update_submission(draft.run_id, draft.day, "accepted", None)
                        raise
                    except SubmissionAmbiguousError:
                        self.store.update_submission(draft.run_id, draft.day, "ambiguous", None)
                        raise
                    except Exception:
                        self.store.update_submission(draft.run_id, draft.day, "failed", None)
                        self.store.release_failed_submission_lock(draft.run_id, draft.day)
                        raise

                    final_st = "accepted" if clock.get("mode") == "auto" else "executed"
                    result = {**res, "used_fallback": used_fallback, "submitted_plan": payload_to_send}
                    self.store.update_submission(draft.run_id, draft.day, final_st, result)
                    return {"status": final_st, "response": result, "draft_id": draft.draft_id}

            try:
                out = await asyncio.to_thread(_do_submit)
            except ValueError:
                self.request_replan("submission_refresh")
                raise
            if self.latest and self.latest.draft.draft_id == draft_id:
                self.latest.draft = self.latest.draft.model_copy(update={"status": "submitted"})
                self.latest.clock["plan_submitted_today"] = out["status"] == "accepted"
            self.broadcaster.publish("submission_update", out)
            if out["status"] == "executed":
                self.request_replan("after_manual_submit")
            return out

    async def _auto_submit_cutoff(self, day: int) -> None:
        if self.latest is None or self.latest.draft.day != day:
            await self._execute_replan()
        if self.latest is None or self.latest.draft.day != day:
            return
        if self.store.get_submission(self.latest.run_id, day) is not None:
            return
        try:
            await self.submit_draft(
                self.latest.draft.draft_id,
                actor="auto-cutoff",
                auto_fallback_if_unapproved=True,
            )
            logger.info("Auto-cutoff submitted draft %s for Day %s", self.latest.draft.draft_id, day)
        except DuplicateSubmissionError:
            pass
        except Exception as exc:
            logger.warning("Auto-cutoff submit failed for Day %s: %s", day, exc)
