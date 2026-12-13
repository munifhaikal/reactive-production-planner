"""Tests for planner.store and planner.events.ingest (T2)."""
from __future__ import annotations

from planner.config import Settings
from planner.events.ingest import ingest_briefing
from planner.models import Approval, ApprovalItem, PlanDraft, Submission, utc_now
from planner.sim_client import SimClient
from planner.store import Store


def test_messages_survive_day_advance_and_reset_creates_new_run(sim_server: str) -> None:
    settings = Settings(sim_url=sim_server, practice_mode=True)
    store = Store(":memory:")
    with SimClient(sim_server, settings=settings) as client:
        # Advance days 1 -> 5 so Day 5 supplier delay message arrives
        for d in range(1, 5):
            b = client.get_briefing()
            ing = ingest_briefing(store, b, client.get_master)
            run_id_initial = ing.run_id
            client.submit_plan({"day": d, "runs": [], "overtime": {}, "purchases": []})

        b5 = client.get_briefing()
        assert b5["day"] == 5
        assert len(b5["inbox"]) >= 1
        ing5 = ingest_briefing(store, b5, client.get_master)
        assert ing5.run_id == run_id_initial
        assert len(ing5.new_messages) >= 1

        # Advance Day 5 -> Day 6; simulator clears inbox, but store preserves Day 5 message
        client.submit_plan({"day": 5, "runs": [], "overtime": {}, "purchases": []})
        b6 = client.get_briefing()
        assert b6["day"] == 6
        ing6 = ingest_briefing(store, b6, client.get_master)
        assert ing6.run_id == run_id_initial
        persisted = store.list_messages(run_id_initial)
        assert any(m.day == 5 for m in persisted)

        # Reset to practice2 -> Day goes back to 1 -> new run_id created
        client.reset("practice2.json")
        b_reset = client.get_briefing()
        ing_reset = ingest_briefing(store, b_reset, client.get_master)
        assert ing_reset.reset_detected is True
        assert ing_reset.run_id != run_id_initial
        assert store.list_messages(ing_reset.run_id) == []
    store.close()


def test_submission_lock_and_approval_invalidation() -> None:
    store = Store(":memory:")
    run_id = store.create_run({"calendar": {"1": "Mon 07 Dec 2026"}})

    d1 = PlanDraft(
        draft_id="d1",
        run_id=run_id,
        day=1,
        version=1,
        input_revision="rev1",
        payload={"day": 1, "runs": [], "overtime": {}, "purchases": []},
        approvals_needed=[
            ApprovalItem(
                item_id="exp-1",
                kind="expedite",
                cost_rm=1500.0,
                with_action="Arrives Day 3",
                without_action="Late by 5 days",
                deadline="Today",
            )
        ],
    )
    store.save_draft(d1)
    updated = store.save_approval(
        Approval(draft_id="d1", item_id="exp-1", decision="approve", actor="approver", at=utc_now())
    )
    assert updated is not None and updated.status == "approved"

    # Saving v2 draft supersedes d1
    d2 = d1.model_copy(update={"draft_id": "d2", "version": 2, "status": "draft"})
    store.save_draft(d2)
    assert store.get_draft("d1").status == "superseded"

    # Atomic day-level submission lock
    sub1 = Submission(run_id=run_id, day=1, draft_id="d2", payload_sha256="abc", status="sent")
    sub2 = Submission(run_id=run_id, day=1, draft_id="d2", payload_sha256="abc", status="sent")
    assert store.acquire_submission_lock(sub1) is True
    assert store.acquire_submission_lock(sub2) is False
    store.close()
