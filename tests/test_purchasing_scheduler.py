"""Tests for purchasing and deterministic scheduling (T5, T6)."""
from __future__ import annotations

from planner.config import Settings
from planner.planning.fallback import build_fallback_plan
from planner.planning.projection import project_world
from planner.planning.purchasing import choose_purchases
from planner.planning.scheduler import schedule_today
from planner.planning.validator import validate_plan
from planner.sim_client import SimClient
from planner.state.history import load_history_profiles
from planner.state.world import WorldState


def test_day1_purchasing_and_scheduler_valid(sim_server: str) -> None:
    settings = Settings(sim_url=sim_server, practice_mode=True)
    history = load_history_profiles(settings.history_dir)

    with SimClient(sim_server, settings=settings) as client:
        master = client.get_master()
        b1 = client.get_briefing()
        world = WorldState(
            run_id="r1",
            day=1,
            last_day=b1["last_day"],
            master=master,
            briefing=b1,
            history=history,
            facts=[],
        )
        proj = project_world(world)
        purchases, recs = choose_purchases(world, proj, allow_expedite=True)
        sched = schedule_today(world, proj, allow_overtime=True)

        plan = {
            "day": 1,
            "runs": sched.runs,
            "overtime": sched.overtime,
            "purchases": purchases,
        }
        val = validate_plan(world, plan, settings=settings)
        assert val.is_valid, f"Validation errors: {val.errors}"

        # Every purchase is a valid supplier pair & rounded
        for pu in purchases:
            opts = [
                o
                for o in master["materials"][pu["material"]]["supplier_options"]
                if o["supplier"] == pu["supplier"]
            ]
            assert len(opts) == 1
            assert pu["qty"] >= opts[0]["moq"]
            assert pu["qty"] % opts[0]["order_multiple"] == 0

        # Overseas-only parts (IC-WIFI / DISPLAY) should be covered on Day 1
        bought_mats = {pu["material"] for pu in purchases}
        assert "DISPLAY" in bought_mats or "IC-WIFI" in bought_mats
        assert len(recs) == len(purchases)

        # Fallback plan is also valid
        fb = build_fallback_plan(world)
        fb_val = validate_plan(world, fb, settings=settings)
        assert fb_val.is_valid


def test_expedite_credits_order_starved_before_bridge_start(sim_server: str) -> None:
    """Order starved on today (Day 1) with deficit persisting into bridge_start (Day 3) triggers expedite."""
    settings = Settings(sim_url=sim_server, practice_mode=True)
    history = load_history_profiles(settings.history_dir)

    with SimClient(sim_server, settings=settings) as client:
        master = client.get_master()
        b1 = client.get_briefing()
        # Craft a briefing where an urgent SM900 order needs DISPLAY immediately (stock=0, no open PO)
        b_mod = dict(b1)
        b_mod["stock"] = {k: v for k, v in b1["stock"].items() if k != "DISPLAY"}
        b_mod["purchase_orders"] = [p for p in b1["purchase_orders"] if p["material"] != "DISPLAY"]
        b_mod["orders"] = [
            {
                "id": "O9901",
                "product": "SM900",
                "qty": 300,
                "due": 5,
                "penalty_per_day": 1000,
                "rush": True,
                "received_day": 1,
                "wip": {"S1": 300, "S2": 300, "S5": 300, "S6": 0},
            }
        ]
        world = WorldState(
            run_id="r-exp",
            day=1,
            last_day=25,
            master=master,
            briefing=b_mod,
            history=history,
            facts=[],
        )
        proj = project_world(world)
        purchases, recs = choose_purchases(world, proj, allow_expedite=True)
        disp_exp = [p for p in purchases if p["material"] == "DISPLAY" and p["expedite"]]
        assert len(disp_exp) == 1, f"Expected DISPLAY bridge expedite, got {purchases}"
