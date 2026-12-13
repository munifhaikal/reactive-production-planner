"""HTTP API for the factory simulator.
Environment: SCENARIO (json path), ALLOW_RESET (1 = practice features on: reset, clock control, inject),
MODE (manual | auto), DAY_SECONDS (length of one simulated day in real seconds when MODE=auto, e.g. 1800 = 30 minutes)."""
import json
import os
import queue
import threading
import time

from flask import Flask, Response, jsonify, request

import master as M
from sim import Sim

app = Flask(__name__)
SCEN = os.getenv("SCENARIO", os.path.join(os.path.dirname(__file__), "..", "scenarios", "practice1.json"))
lock = threading.RLock()
state = {"sim": Sim(SCEN), "mode": os.getenv("MODE", "manual"), "day_seconds": float(os.getenv("DAY_SECONDS", "1800")), "paused": False,
         "day_started": time.time(), "submitted": False}
listeners = []


def publish(event, data):
    msg = f"event: {event}\ndata: {json.dumps(data)}\n\n"
    for q in list(listeners):
        q.put(msg)


def clock_info():
    s = state["sim"]
    left = None
    if state["mode"] == "auto" and not state["paused"] and s.day <= s.days:
        left = max(0, state["day_seconds"] - (time.time() - state["day_started"]))
    return dict(mode=state["mode"], paused=state["paused"], day=s.day, last_day=s.days, finished=s.day > s.days,
                day_seconds=state["day_seconds"], seconds_left_in_day=None if left is None else round(left, 1), plan_submitted_today=state["submitted"])


def after_day(res):
    s = state["sim"]
    state["day_started"] = time.time(); state["submitted"] = False
    publish("day_started", dict(day=s.day, finished=s.day > s.days, new_messages=len(s.inbox), cost_so_far=s.total_cost()))
    return res


def ticker():
    while True:
        time.sleep(0.5)
        with lock:
            s = state["sim"]
            if state["mode"] != "auto" or state["paused"] or s.day > s.days:
                continue
            if time.time() - state["day_started"] >= state["day_seconds"]:
                if not state["submitted"]:
                    publish("plan_missed", dict(day=s.day, note="no plan received; the factory ran idle"))
                p = state.pop("pending", None) or {}
                after_day(s.submit(p))


threading.Thread(target=ticker, daemon=True).start()


@app.get("/")
def index():
    return jsonify(service="Kenari Electronics factory simulator",
                   endpoints=["/master", "/briefing", "/plan (POST, ?dry_run=1)", "/report", "/clock (GET, POST)", "/events/stream (server-sent events)", "/inject (POST, practice)", "/reset (POST, practice)"])


@app.get("/master")
def master():
    return jsonify(
        stations={k: dict(name=v[0], capacity_min_per_day=v[1], setup_min=v[2]) for k, v in M.STATIONS.items()},
        overtime=dict(max_min_per_station_per_day=M.OT_MAX_MIN, cost_per_min=M.OT_COST_PER_MIN),
        products={k: dict(name=v[0], routing_min_per_unit=v[1], bom=[dict(material=m, qty=q, station=s) for m, q, s in v[2]]) for k, v in M.PRODUCTS.items()},
        materials={k: dict(name=v[0], unit_cost=v[1], supplier_options=[dict(supplier=o[0], lead_days=o[1], moq=o[2], order_multiple=o[3], price_factor=o[4]) for o in v[2]]) for k, v in M.MATERIALS.items()},
        suppliers=M.SUPPLIERS, expedite=dict(lead_days=M.EXPEDITE_LEAD, price_factor=M.EXPEDITE_PREMIUM),
        costs=dict(holding_rate_per_day=M.HOLD_RATE), calendar=state["sim"].sc.get("calendar", {}))


@app.get("/briefing")
def briefing():
    with lock:
        b = state["sim"].briefing(); b["clock"] = clock_info()
        return jsonify(b)


@app.post("/plan")
def plan():
    body = request.get_json(force=True, silent=True) or {}
    with lock:
        s = state["sim"]
        if body.get("day") not in (None, s.day):
            return jsonify(error=f"plan is for day {body.get('day')} but the current planning day is {s.day}"), 400
        dry = request.args.get("dry_run") == "1"
        if dry:
            return jsonify(s.submit(body, dry_run=True))
        if state["mode"] == "auto" and state["submitted"]:
            return jsonify(error="a plan for this day was already submitted; it runs when the day ends"), 409
        if state["mode"] == "auto":
            state["submitted"] = True
            state["pending"] = body
            return jsonify(accepted=True, runs_when="end of the simulated day", clock=clock_info())
        return jsonify(after_day(s.submit(body)))


@app.get("/clock")
def get_clock():
    with lock:
        return jsonify(clock_info())


@app.post("/clock")
def set_clock():
    if os.getenv("ALLOW_RESET", "1") != "1":
        return jsonify(error="clock control disabled"), 403
    b = request.get_json(force=True, silent=True) or {}
    with lock:
        if "mode" in b and b["mode"] in ("manual", "auto"): state["mode"] = b["mode"]
        if "day_seconds" in b: state["day_seconds"] = max(2.0, float(b["day_seconds"]))
        if "paused" in b: state["paused"] = bool(b["paused"])
        state["day_started"] = time.time()
        publish("clock", clock_info())
        return jsonify(clock_info())


@app.post("/clock/skip")
def skip_day():
    """Practice: end the current day now (runs the submitted plan, or idle if none)."""
    if os.getenv("ALLOW_RESET", "1") != "1":
        return jsonify(error="disabled"), 403
    with lock:
        s = state["sim"]
        plan_ = state.pop("pending", None) or {}
        state["submitted"] = False
        return jsonify(after_day(s.submit(plan_)))


@app.post("/inject")
def inject():
    if os.getenv("ALLOW_RESET", "1") != "1":
        return jsonify(error="inject disabled"), 403
    e = request.get_json(force=True, silent=True) or {}
    with lock:
        try:
            eid = state["sim"].inject(e)
        except Exception as ex:
            return jsonify(error=str(ex)), 400
        publish("event_injected", dict(id=eid, type=e.get("type"), day=state["sim"].day))
        return jsonify(ok=True, id=eid)


@app.get("/events/stream")
def stream():
    q = queue.Queue(); listeners.append(q)
    def gen():
        try:
            yield "event: hello\ndata: {}\n\n"
            while True:
                try:
                    yield q.get(timeout=15)
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            listeners.remove(q)
    return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/report")
def report():
    with lock:
        return jsonify(state["sim"].report())


@app.post("/reset")
def reset():
    if os.getenv("ALLOW_RESET", "1") != "1":
        return jsonify(error="reset disabled"), 403
    path = (request.get_json(silent=True) or {}).get("scenario")
    p = os.path.join(os.path.dirname(__file__), "..", "scenarios", os.path.basename(path)) if path else SCEN
    with lock:
        state["sim"] = Sim(p); state["submitted"] = False; state.pop("pending", None); state["day_started"] = time.time()
        publish("reset", dict(scenario=state["sim"].name))
        return jsonify(ok=True, scenario=state["sim"].name)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8090")), threaded=True)
