"""Tests for planner.planning.validator (T3): exact simulator parity on 50 random plans."""
from __future__ import annotations

import random

from planner.config import Settings
from planner.models import BreakdownFact, Fact
from planner.planning.validator import limited_runs, simulate_day_local, trim_runs_to_execution, validate_plan
from planner.sim_client import SimClient
from planner.state.history import load_history_profiles
from planner.state.world import WorldState


def test_local_predictor_matches_simulator_dry_run_50_random_plans(sim_server: str) -> None:
    settings = Settings(sim_url=sim_server, practice_mode=True)
    history = load_history_profiles(settings.history_dir)
    rng = random.Random(42)

    with SimClient(sim_server, settings=settings) as client:
        master = client.get_master()
        briefing = client.get_briefing()
        world = WorldState(
            run_id="r-test",
            day=briefing["day"],
            last_day=briefing["last_day"],
            master=master,
            briefing=briefing,
            history=history,
            facts=[],
        )

        orders = briefing["orders"]
        stations = list(master["stations"].keys())
        materials = list(master["materials"].keys())

        for trial in range(50):
            runs = []
            for _ in range(rng.randint(1, 10)):
                o = rng.choice(orders)
                route = list(master["products"][o["product"]]["routing_min_per_unit"].keys())
                st = rng.choice(route)
                qty = rng.randint(1, o["qty"] + 40)
                runs.append({"order": o["id"], "station": st, "qty": qty})

            ot = {}
            for st in rng.sample(stations, rng.randint(0, 2)):
                ot[st] = rng.choice([0, 30, 60, 120])

            purchases = []
            for m in rng.sample(materials, rng.randint(0, 3)):
                opt = rng.choice(master["materials"][m]["supplier_options"])
                purchases.append(
                    {
                        "material": m,
                        "supplier": opt["supplier"],
                        "qty": rng.randint(50, 1200),
                        "expedite": rng.choice([False, True]),
                    }
                )

            plan = {
                "day": briefing["day"],
                "runs": runs,
                "overtime": ot,
                "purchases": purchases,
            }
            local = simulate_day_local(world, plan)
            dry = client.dry_run(plan)

            assert len(local["runs"]) == len(dry["runs"]), f"trial {trial}"
            for lr, dr in zip(local["runs"], dry["runs"]):
                assert lr["order"] == dr["order"]
                assert lr["station"] == dr["station"]
                assert lr["requested"] == dr["requested"]
                assert lr["done"] == dr["done"], f"trial {trial}: {lr} != {dr}"
                assert lr["limited_by"] == dr["limited_by"], f"trial {trial}: {lr} != {dr}"
            assert local["capacity_used"] == dry["capacity_used"]


def test_validator_rejects_overtime_on_down_station_and_caps(sim_server: str) -> None:
    settings = Settings(sim_url=sim_server, practice_mode=True, max_purchase_value_rm=1000.0)
    history = load_history_profiles(settings.history_dir)
    with SimClient(sim_server, settings=settings) as client:
        master = client.get_master()
        briefing = client.get_briefing()
        down_fact = Fact(
            fact_id="f1",
            run_id="r1",
            source_msg_id="M0001",
            day=1,
            type="breakdown",
            evidence="S2 DOWN",
            payload=BreakdownFact(station="S2", start_day=1, loss_min_per_day={1: 480}),
        )
        world = WorldState(
            run_id="r1",
            day=1,
            last_day=25,
            master=master,
            briefing=briefing,
            history=history,
            facts=[down_fact],
        )
        bad_plan = {
            "day": 1,
            "runs": [],
            "overtime": {"S2": 60},
            "purchases": [
                {"material": "IC-WIFI", "supplier": "PACIFIC-ASIA", "qty": 500, "expedite": True}
            ],
        }
        res = validate_plan(world, bad_plan, settings=settings)
        assert res.is_valid is False
        assert any("DOWN" in e for e in res.errors)
        assert any("cap" in e for e in res.errors)


def test_preview_trim_preserves_scrap_and_station_sequence(sim_server: str) -> None:
    settings = Settings(sim_url=sim_server, practice_mode=True)
    with SimClient(sim_server, settings=settings) as client:
        world = WorldState(
            "r1", 1, 25, client.get_master(), client.get_briefing(),
            load_history_profiles(settings.history_dir),
        )
        order = next(o for o in world.briefing["orders"] if o["product"] == "SA700")
        plan = {
            "day": 1,
            "runs": [{"order": order["id"], "station": s, "qty": 10_000} for s in ("S2", "S1")],
            "purchases": [],
            "overtime": {},
        }
        preview = client.dry_run(plan)
        assert limited_runs(preview)
        assert any(run.get("scrapped", 0) > 0 for run in preview["runs"])
        trimmed = trim_runs_to_execution(world, plan, preview)
        result = client.dry_run(trimmed)
        assert not limited_runs(result)
        assert result["capacity_used"] == preview["capacity_used"]
        assert [run["done"] for run in result["runs"]] == [run["done"] for run in preview["runs"]]
        assert validate_plan(world, trimmed, settings=settings).is_valid
