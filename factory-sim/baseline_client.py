"""A deliberately simple example client: earliest-due-date scheduling and a naive reorder rule.
It does NOT read the inbox, ignores ECNs, supplier delays and breakdown estimates, and never re-optimises.
Your solution must do better. Usage: python baseline_client.py [http://localhost:8090]"""
import json
import math
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8090"


def call(path, body=None):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None, headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req))


master = call("/master")
ST, PR, MT = master["stations"], master["products"], master["materials"]
while True:
    b = call("/briefing")
    if b["finished"]:
        break
    cap = {s: ST[s]["capacity_min_per_day"] * {"UP": 1, "DEGRADED": 0.5, "DOWN": 0}[b["station_status"][s]] for s in ST}
    stock = dict(b["stock"])
    last = dict(b["last_product_on_station"])
    plan_done = {o["id"]: dict(o["wip"]) for o in b["orders"]}
    runs = []
    for o in sorted(b["orders"], key=lambda o: (o["due"], -o["penalty_per_day"])):
        route = list(PR[o["product"]]["routing_min_per_unit"])
        for i, s in enumerate(route):
            ct = PR[o["product"]]["routing_min_per_unit"][s]
            avail = math.ceil(o["qty"] * 1.03) - plan_done[o["id"]][s] if i == 0 else plan_done[o["id"]][route[i - 1]] - plan_done[o["id"]][s]
            setup = 0 if last[s] == o["product"] else ST[s]["setup_min"]
            capq = int((cap[s] - setup) // ct) if cap[s] > setup else 0
            lines = [l for l in PR[o["product"]]["bom"] if l["station"] == s]
            matq = min([int(stock.get(l["material"], 0) // l["qty"]) for l in lines] or [10 ** 9])
            q = min(avail, capq, matq)
            if q <= 0:
                continue
            runs.append(dict(order=o["id"], station=s, qty=q))
            cap[s] -= setup + q * ct
            last[s] = o["product"]
            plan_done[o["id"]][s] += q
            for l in lines:
                stock[l["material"]] -= l["qty"] * q
    need, onorder = {}, {}
    for o in b["orders"]:
        for l in PR[o["product"]]["bom"]:
            rem = o["qty"] - o["wip"][[x for x in PR[o["product"]]["routing_min_per_unit"]][0]]
            need[l["material"]] = need.get(l["material"], 0) + max(0, rem) * l["qty"]
    for p in b["purchase_orders"]:
        onorder[p["material"]] = onorder.get(p["material"], 0) + p["qty"]
    buys = []
    for m, n in need.items():
        short = n - b["stock"].get(m, 0) - onorder.get(m, 0)
        if short > 0 and m in MT:
            opt = sorted(MT[m]["supplier_options"], key=lambda x: x["lead_days"])[0]
            buys.append(dict(material=m, supplier=opt["supplier"], qty=int(short * 1.1), expedite=False))
    r = call("/plan?dry_run=0", dict(day=b["day"], runs=runs, purchases=buys))
rep = call("/report")
print(json.dumps(rep, indent=1))
