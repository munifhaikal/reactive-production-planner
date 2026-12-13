"""Tests for planner.planning.explain (T10): grounded reasons, diffs, and approval triggers."""
from __future__ import annotations

from planner.config import Settings
from planner.events.ingest import ingest_briefing
from planner.models import BreakdownFact, Fact, PlanDraft
from planner.planning.engine import build_draft_for_ingest
from planner.planning.explain import compute_draft_diff
from planner.sim_client import SimClient
from planner.state.history import load_history_profiles
from planner.store import Store


def test_explain_reasons_grounded_and_approvals_flagged(sim_server: str) -> None:
    settings = Settings(
        sim_url=sim_server,
        practice_mode=True,
        ot_approval_threshold_rm=10.0,
        purchase_approval_threshold_rm=500.0,
    )
    store = Store(":memory:")
    history = load_history_profiles(settings.history_dir)

    with SimClient(sim_server, settings=settings) as sim:
        b1 = sim.get_briefing()
        ing = ingest_briefing(store, b1, sim.get_master)
        # Add a low-confidence pending breakdown fact to test approval + explanation grounding
        low_fact = Fact(
            fact_id=f"{ing.run_id}:M99:0",
            run_id=ing.run_id,
            source_msg_id="M99",
            day=1,
            type="breakdown",
            evidence="Oven acting up",
            status="pending",
            confidence=0.55,
            payload=BreakdownFact(station="S2", start_day=1, loss_min_per_day={1: 120}),
        )
        store.save_fact(low_fact)

        draft, world, proj, recs = build_draft_for_ingest(
            store=store,
            sim=sim,
            ingest=ing,
            settings=settings,
            history=history,
            use_messages=True,
            run_dry_preview=True,
        )

        assert len(draft.reasons) >= 1
        assert any(low_fact.fact_id in r.fact_ids for r in draft.reasons)
        # Approval items must flag pending low-confidence fact & large purchase
        kinds = {a.kind for a in draft.approvals_needed}
        assert "low_confidence_fact" in kinds
        assert "large_purchase" in kinds
        assert draft.status == "draft"

        # Every reason citing a material or station must exist in draft or master
        for r in draft.reasons:
            if r.target.startswith("purchase:"):
                mat = r.target.split(":", 1)[1]
                assert any(p["material"] == mat for p in draft.payload["purchases"])
            if r.target.startswith("overtime:"):
                st = r.target.split(":", 1)[1]
                assert st in draft.payload["overtime"]

        # Diff computation between two drafts
        diff = compute_draft_diff(
            draft,
            {"day": 1, "runs": [], "overtime": {"S5": 30}, "purchases": []},
            {"predicted_late_orders": 0, "predicted_day_cost_rm": 100.0},
            ["manual replan"],
        )
        assert diff.prev_draft_id == draft.draft_id
        assert "S5" in diff.overtime_changes
    store.close()


def test_duplicate_replan_keeps_last_before_after_diff(sim_server: str) -> None:
    """A repeated event with unchanged inputs must not blank the before/after view."""
    settings = Settings(sim_url=sim_server, practice_mode=True)
    store = Store(":memory:")
    history = load_history_profiles(settings.history_dir)

    with SimClient(sim_server, settings=settings) as sim:
        drafts = []
        for trigger in ("first", "duplicate"):
            ing = ingest_briefing(store, sim.get_briefing(), sim.get_master)
            draft, *_ = build_draft_for_ingest(
                store=store, sim=sim, ingest=ing, settings=settings,
                history=history, use_messages=False, triggers=[trigger],
            )
            drafts.append(draft)

    assert drafts[1].version == drafts[0].version + 1
    assert drafts[0].diff is not None and drafts[0].diff.new_runs
    assert drafts[1].diff == drafts[0].diff
    store.close()
