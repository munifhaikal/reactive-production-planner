"""Tests for planner.state.world and planner.planning.projection (T4)."""
from __future__ import annotations

from planner.config import Settings
from planner.models import EcnFact, Fact, SupplierDelayFact
from planner.planning.projection import project_world
from planner.sim_client import SimClient
from planner.state.history import load_history_profiles
from planner.state.world import WorldState


def test_practice1_day8_ecn041_and_day5_delay_projection(sim_server: str) -> None:
    """T4 Acceptance: Practice 1 Day 8 with ECN-041 + Day 5 delay shows PO9008 ETA=Day 9 & IC-WIFI2 shortage from Day 14."""
    settings = Settings(sim_url=sim_server, practice_mode=True)
    history = load_history_profiles(settings.history_dir)

    with SimClient(sim_server, settings=settings) as client:
        master = client.get_master()
        # Advance cleanly days 1..7 with empty runs (PO9008 stays open until Day 9? Wait: without delay sim delivers PO9008 on Day 6,
        # WITH Day 5 delay sim delays PO9008 to Day 9 automatically in sim!)
        for d in range(1, 8):
            client.submit_plan({"day": d, "runs": [], "overtime": {}, "purchases": []})

        b8 = client.get_briefing()
        assert b8["day"] == 8
        # Verify PO9008 is still OPEN in briefing (because sim delayed its actual arrival to Day 9, while promised_arrival=6)
        po9008 = [p for p in b8["purchase_orders"] if p["id"] == "PO9008"]
        assert len(po9008) == 1
        assert po9008[0]["promised_arrival"] == 6

        delay_fact = Fact(
            fact_id="f-delay5",
            run_id="r1",
            source_msg_id="M-d5",
            day=5,
            type="supplier_delay",
            evidence="delayed by about 3 working days",
            payload=SupplierDelayFact(
                supplier="PACIFIC-ASIA",
                arrival_from=6,
                arrival_to=10,
                delay_days=3,
                approximate=True,
            ),
        )
        ecn_fact = Fact(
            fact_id="f-ecn41",
            run_id="r1",
            source_msg_id="M-d8",
            day=8,
            type="ecn",
            evidence="replace IC-WIFI with IC-WIFI2",
            payload=EcnFact(
                ecn_id="ECN-041",
                product="GW300",
                effective_day=14,
                remove_material="IC-WIFI",
                add_material="IC-WIFI2",
                add_qty=1.0,
                add_station="S1",
            ),
        )

        world = WorldState(
            run_id="r1",
            day=8,
            last_day=b8["last_day"],
            master=master,
            briefing=b8,
            history=history,
            facts=[delay_fact, ecn_fact],
        )

        # PO9008 estimated arrival must be Day 9
        assert world.po_etas["PO9008"].promised_day == 6
        assert world.po_etas["PO9008"].estimated_day == 9
        assert "f-delay5" in world.po_etas["PO9008"].applied_delay_fact_ids
        same_day_purchase = {**po9008[0], "id": "NEW-PO", "ordered_day": 5}
        next_world = WorldState(
            "r1", 8, b8["last_day"], master,
            {**b8, "purchase_orders": [*b8["purchase_orders"], same_day_purchase]},
            history, [delay_fact, ecn_fact],
        )
        assert next_world.po_etas["NEW-PO"].estimated_day == same_day_purchase["promised_arrival"]

        # Effective BOM check for GW300 before/after Day 14
        bom_13 = {m for m, _, _ in world.effective_bom("GW300", 13)}
        bom_14 = {m for m, _, _ in world.effective_bom("GW300", 14)}
        assert "IC-WIFI" in bom_13 and "IC-WIFI2" not in bom_13
        assert "IC-WIFI2" in bom_14 and "IC-WIFI" not in bom_14

        proj = project_world(world)
        wifi2 = proj.materials["IC-WIFI2"]
        assert wifi2.first_shortage_day is not None
        assert wifi2.first_shortage_day >= 14
        assert len(wifi2.affected_orders) >= 1
