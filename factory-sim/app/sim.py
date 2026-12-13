"""Factory simulator for Kenari Electronics (fictional SMT electronics maker). No database, no legacy system.
One planning day at a time: read the briefing, submit a plan for that day, the simulator executes it and moves on."""
import copy
import json
import math

import master as M

STATION_ORDER = sorted(M.STATIONS)


class Sim:
    def __init__(self, scenario):
        sc = scenario if isinstance(scenario, dict) else json.load(open(scenario))
        self.sc = sc
        self.name = sc["name"]
        self.days = sc["days"]
        self.day = 1
        self.orders = {}          # id -> dict
        self.stock = dict(sc["stock"])
        self.pos = {}             # id -> dict
        self.po_seq = 0
        self.prev_product = {s: None for s in M.STATIONS}
        self.inbox = []
        self.msg_seq = 0
        self.announced = set()
        self.ecn = []             # active bom changes (all, effective by day)
        self.delays = []          # applied supplier delay records (for the log)
        self.holds_done = set()
        self.log = []             # execution log (what really happened each day)
        self.cost = dict(late_penalty=0.0, overtime=0.0, expedite=0.0, holding=0.0, waste=0.0, obsolete=0.0)
        self.kpi = dict(orders_total=0, orders_done=0, on_time=0, late_days=0, shortage_events=0, shortage_units=0, idle_minutes_lost=0)
        for o in sc["orders"]:
            self._add_order(o)
        for p in sc["pos"]:
            self.po_seq += 1
            self.pos[p["id"]] = dict(p, ordered_day=0, promised=p["arrival"], actual=p["arrival"], status="OPEN")
        self.loss = {}            # (station, day) -> minutes lost
        self.scrap_ev = []        # (station, product|None, scrap, days)
        for e in sc["events"]:
            if e["type"] == "breakdown":
                for d, m in e["loss"].items():
                    k = (e["station"], int(d)); self.loss[k] = self.loss.get(k, 0) + m
            elif e["type"] == "yield_drop":
                self.scrap_ev.append(e)
            elif e["type"] == "bom_change":
                self.ecn.append(e)
        self._announce(1)

    # ---------------- helpers
    def _add_order(self, o):
        self.orders[o["id"]] = dict(o, done={s: 0 for s in M.PRODUCTS[o["product"]][1]}, status="OPEN", complete_day=None, mat_cost=0.0, cancelled=False)
        self.kpi["orders_total"] += 1

    def bom(self, product, day):
        lines = [list(x) for x in M.PRODUCTS[product][2]]
        for e in sorted(self.ecn, key=lambda x: x["effective_day"]):
            if e["product"] == product and day >= e["effective_day"]:
                lines = [l for l in lines if l[0] != e["remove"]["material"]]
                lines.append([e["add"]["material"], e["add"]["qty"], e["add"]["station"]])
        return [tuple(l) for l in lines]

    def _msg(self, text, sender, channel):
        self.msg_seq += 1
        self.inbox.append(dict(id=f"M{self.msg_seq:04d}", day=self.day, from_=sender, channel=channel, text=text))

    def _announce(self, d):
        if d in self.announced:
            return
        self.announced.add(d)
        for e in self.sc["events"]:
            if e["announce_day"] == d:
                self._apply(e)

    def _apply(self, e):
        t = e["type"]
        if t == "new_order":
            self._add_order(e["order"])
        elif t == "change_order":
            o = self.orders.get(e["order_id"])
            if o and o["status"] == "OPEN":
                if e.get("cancel"):
                    o["status"], o["cancelled"] = "CANCELLED", True
                    self.cost["waste"] += o["mat_cost"]
                else:
                    if "qty" in e: o["qty"] = e["qty"]
                    if "due" in e: o["due"] = e["due"]
        elif t == "supplier_delay":
            for p in self.pos.values():
                if p["status"] == "OPEN" and p["supplier"] == e["supplier"] and e["arr_from"] <= p["actual"] <= e["arr_to"]:
                    p["actual"] += e["delay_days"]
            self.delays.append(e["id"])
        if e.get("message"):
            self._msg(e["message"]["text"], e["message"]["from"], e["message"]["channel"])

    def inject(self, e):
        """Practice only: add an event that takes effect now (visible in the next briefing)."""
        self.inj = getattr(self, "inj", 0) + 1
        e = dict(e, id=f"X{self.inj:03d}", announce_day=self.day)
        t = e["type"]
        if t == "new_order":
            o = e["order"]
            o.setdefault("penalty", 200); o.setdefault("received_day", self.day); o.setdefault("rush", False)
            if o["id"] in self.orders:
                raise ValueError("order id exists")
        if t == "breakdown":
            e["loss"] = {str(k): v for k, v in e["loss"].items()}
            for d, m in e["loss"].items():
                k = (e["station"], int(d)); self.loss[k] = self.loss.get(k, 0) + m
        elif t == "yield_drop":
            self.scrap_ev.append(e)
        elif t == "bom_change":
            self.ecn.append(e)
        self.sc["events"].append(e)
        self._apply(e)
        return e["id"]

    def station_cap(self, s, d, overtime=0):
        return max(0, M.STATIONS[s][1] + overtime - self.loss.get((s, d), 0))

    def scrap(self, s, product, d):
        base = {"S5": 0.01}.get(s, 0.005)
        for e in self.scrap_ev:
            if e["station"] == s and d in e["days"] and e.get("product") in (None, product):
                base = max(base, e["scrap"])
        return base

    # ---------------- briefing (what a planner sees)
    def briefing(self):
        d = self.day
        status = {}
        for s in M.STATIONS:
            known = {k[1]: m for k, m in self.loss.items() if k[0] == s and self._known(s, k[1], d)}
            loss = known.get(d, 0)
            status[s] = "DOWN" if loss >= M.STATIONS[s][1] else ("DEGRADED" if loss else "UP")
        open_orders = []
        for o in self.orders.values():
            if o["status"] == "OPEN":
                open_orders.append(dict(id=o["id"], product=o["product"], qty=o["qty"], due=o["due"], penalty_per_day=o["penalty"], rush=o.get("rush", False),
                                        received_day=o["received_day"], wip=o["done"]))
        return dict(day=d, last_day=self.days, finished=d > self.days, inbox=list(self.inbox), orders=open_orders,
                    stock={k: v for k, v in sorted(self.stock.items()) if v}, 
                    purchase_orders=[dict(id=p["id"], material=p["material"], supplier=p["supplier"], qty=p["qty"], ordered_day=p["ordered_day"], promised_arrival=p["promised"])
                                     for p in self.pos.values() if p["status"] == "OPEN"],
                    station_status=status, last_product_on_station=dict(self.prev_product), cost_so_far=self.total_cost())

    def _known(self, s, day, today):
        """A loss is visible to the planner once its announcing event has been announced."""
        for e in self.sc["events"]:
            if e["type"] == "breakdown" and e["station"] == s and str(day) in {str(k) for k in e["loss"]}:
                return e["announce_day"] <= today
        return True

    # ---------------- execute one day
    def submit(self, plan, dry_run=False):
        if dry_run:
            return copy.deepcopy(self)._run(plan, True)
        return self._run(plan, False)

    def _run(self, plan, dry):
        d = self.day
        if d > self.days:
            return dict(error="scenario finished")
        res = dict(day=d, runs=[], purchases=[], warnings=[], capacity_used={})
        # arrivals
        for p in self.pos.values():
            if p["status"] == "OPEN" and p["actual"] <= d:
                self.stock[p["material"]] = self.stock.get(p["material"], 0) + p["qty"]
                p["status"] = "RECEIVED"; res.setdefault("arrivals", []).append(dict(po=p["id"], material=p["material"], qty=p["qty"]))
        for e in self.sc["events"]:
            if e["type"] == "quality_hold" and e["day"] == d and e["id"] not in self.holds_done:
                self.holds_done.add(e["id"])
                q = min(e["qty"], self.stock.get(e["material"], 0)); self.stock[e["material"]] -= q
                res.setdefault("holds", []).append(dict(material=e["material"], qty=q))
        # purchases
        for pu in plan.get("purchases", []):
            m, sup, qty = pu.get("material"), pu.get("supplier"), int(pu.get("qty", 0))
            opt = [o for o in M.MATERIALS.get(m, (0, 0, []))[2] if o[0] == sup]
            if not opt or qty <= 0:
                res["warnings"].append(f"purchase rejected: {pu}"); continue
            _, lead, moq, mult, pf = opt[0]
            qty = max(qty, moq); qty = int(math.ceil(qty / mult) * mult)
            exp = bool(pu.get("expedite"))
            lead = M.EXPEDITE_LEAD if exp else lead
            self.po_seq += 1
            pid = f"PO{self.po_seq:04d}"
            if exp:
                self.cost["expedite"] += qty * M.MATERIALS[m][1] * pf * (M.EXPEDITE_PREMIUM - 1)
            self.pos[pid] = dict(id=pid, material=m, supplier=sup, qty=qty, arrival=d + lead, ordered_day=d, promised=d + lead, actual=d + lead, status="OPEN")
            res["purchases"].append(dict(po=pid, material=m, supplier=sup, qty=qty, arrival_day=d + lead, expedite=exp))
        # overtime
        ot = {s: min(max(0, int(v)), M.OT_MAX_MIN) for s, v in plan.get("overtime", {}).items() if s in M.STATIONS}
        for s, v in ot.items():
            self.cost["overtime"] += v * M.OT_COST_PER_MIN
        cap = {s: self.station_cap(s, d, ot.get(s, 0)) for s in M.STATIONS}
        used = {s: 0 for s in M.STATIONS}
        last_prod = dict(self.prev_product)
        runs = sorted([r for r in plan.get("runs", [])], key=lambda r: STATION_ORDER.index(r["station"]) if r.get("station") in M.STATIONS else 99)
        for r in runs:
            oid, s, want = r.get("order"), r.get("station"), int(r.get("qty", 0))
            o = self.orders.get(oid)
            rr = dict(order=oid, station=s, requested=want, done=0, limited_by=None)
            if not o or o["status"] != "OPEN" or s not in M.PRODUCTS[o["product"]][1] or want <= 0:
                rr["limited_by"] = "invalid"; res["runs"].append(rr); continue
            prod = o["product"]; route = list(M.PRODUCTS[prod][1]); i = route.index(s)
            ct = M.PRODUCTS[prod][1][s]
            if i == 0:
                avail = math.ceil(o["qty"] * 1.15) - o["done"][s]
            else:
                avail = o["done"][route[i - 1]] - o["done"][s]
            setup = 0 if last_prod[s] == prod else M.STATIONS[s][2]
            cap_left = cap[s] - used[s]
            cap_qty = int((cap_left - setup) // ct) if cap_left > setup else 0
            bom = [l for l in self.bom(prod, d) if l[2] == s]
            mat_qty = min([int(self.stock.get(m, 0) // q) for m, q, _ in bom] or [10 ** 9])
            qty = min(want, max(avail, 0), cap_qty, mat_qty)
            lim = {want: None}
            if qty < want:
                rr["limited_by"] = min([("wip_or_order", avail), ("capacity", cap_qty), ("material", mat_qty)], key=lambda x: x[1])[0]
            if qty <= 0:
                if rr["limited_by"] == "material":
                    self.kpi["shortage_events"] += 1; self.kpi["shortage_units"] += want
                if rr["limited_by"] == "capacity":
                    self.kpi["idle_minutes_lost"] += 0
                res["runs"].append(rr); continue
            if rr["limited_by"] == "material":
                self.kpi["shortage_events"] += 1; self.kpi["shortage_units"] += want - qty
            used[s] += setup + qty * ct
            last_prod[s] = prod
            for m, q, _ in bom:
                self.stock[m] -= q * qty
                o["mat_cost"] += q * qty * M.MATERIALS[m][1]
            good = int(round(qty * (1 - self.scrap(s, prod, d))))
            o["done"][s] += good
            rr["done"] = good; rr["scrapped"] = qty - good
            res["runs"].append(rr)
        self.prev_product = last_prod
        res["capacity_used"] = {s: dict(used=round(used[s], 1), capacity=cap[s]) for s in M.STATIONS}
        # completions, costs
        for o in self.orders.values():
            if o["status"] == "OPEN":
                last = list(M.PRODUCTS[o["product"]][1])[-1]
                if o["done"][last] >= o["qty"]:
                    o["status"], o["complete_day"] = "DONE", d
                    self.kpi["orders_done"] += 1
                    late = max(0, d - o["due"])
                    self.kpi["on_time"] += 1 if late == 0 else 0
                    self.kpi["late_days"] += late
        for o in self.orders.values():
            if o["status"] == "OPEN" and d >= o["due"]:
                self.cost["late_penalty"] += o["penalty"]
        self.cost["holding"] += sum(v * M.MATERIALS[m][1] for m, v in self.stock.items()) * M.HOLD_RATE
        self.inbox = []
        self.day += 1
        if self.day <= self.days:
            self._announce(self.day)
        else:
            self._finish()
        res["cost_so_far"] = self.total_cost()
        return res

    def _finish(self):
        used = {l[0] for p in M.PRODUCTS for l in self.bom(p, self.days)}
        self.cost["obsolete"] = sum(v * M.MATERIALS[m][1] for m, v in self.stock.items() if m not in used)

    def total_cost(self):
        return round(sum(self.cost.values()), 2)

    def report(self):
        return dict(scenario=self.name, day=self.day, total_cost=self.total_cost(), cost={k: round(v, 2) for k, v in self.cost.items()},
                    kpi=dict(self.kpi, on_time_pct=round(100 * self.kpi["on_time"] / max(1, self.kpi["orders_total"] - sum(1 for o in self.orders.values() if o["cancelled"])), 1),
                             open_orders=sum(1 for o in self.orders.values() if o["status"] == "OPEN")))
