# Capstone 3: Material supply and production planning that reacts to change

You are building an AI-assisted planning system for **Kenari Electronics Sdn Bhd**, a fictional contract maker of electronic products (SMT boards, controllers, power modules, meters). There is **no legacy system**: you get a simulator with an API, a few data files and a stream of messages, like a real planning office.

> Everything here is fictional. Days are working days. Costs are in RM.

## 1. The factory

**Six stations** (capacity in minutes per day; setup minutes are charged when a station switches product):

| Station | Name | Min per day | Setup |
| --- | --- | --- | --- |
| S1 | SMT print and place | 480 | 20 |
| S2 | Reflow and AOI | 480 | 15 |
| S3 | Manual insertion | 720 | 10 |
| S4 | Wave solder | 480 | 25 |
| S5 | Test (ICT/FCT) | 720 | 10 |
| S6 | Final assembly and pack | 720 | 10 |

You may buy up to 120 minutes of **overtime** per station per day (RM 3 per minute).

**Ten products**, each using **only some stations** (always in station order). For example SA700 uses S1 and S2 only; RC500 uses S4, S5, S6; GW300 uses all six. The full routing (minutes per unit) and bill of materials (BOM) are in `GET /master`. Each BOM line says at which station the material is consumed.

**Materials and suppliers:** 35 materials. Most can be bought from a local distributor (3 working days, higher price, small minimum order) or an overseas supplier (7 to 15 days, cheaper, large minimum order). You may **expedite** a purchase (arrives in 2 days, price x1.5).

## 2. The problem

A plan made on Monday is wrong by Tuesday. Things that change:

- **New and rush orders** (heavy late penalty), **changed or cancelled orders** (quantity, due date).
- **Machine breakdowns** (full or partial loss of a station, sometimes found out a day late).
- **BOM changes (ECNs):** a component is replaced or its quantity changes from a given day. Old stock may become useless; new parts have long lead times.
- **Supplier delays** (port congestion, truck breakdown) and **quality holds** that remove stock.
- **Yield drops** (more scrap, so more units must be started).

Every day, planners must decide:
1. **What to produce tomorrow** at each station (which orders, how many units, in what order, overtime or not), so that orders with later stations are fed in time and changeovers stay low.
2. **What to buy now** (which material, from which supplier, how much, expedite or not), looking ahead to expected demand and lead times.

When something changes, the plan must be **re-optimised quickly**, and the planner must be able to say **why**.

## 3. What you get

| File or endpoint | What |
| --- | --- |
| `GET /master` | Stations, products, routing, BOM, materials, suppliers, calendar |
| `GET /briefing` | Today's state: open orders with WIP, stock, open purchase orders, station status, last product on each station, **inbox** of messages |
| `POST /plan` | Submit the plan for today (`?dry_run=1` to test without committing) |
| `GET /report` | Cost and KPIs so far |
| `POST /reset` | Restart a practice scenario (`{"scenario": "practice2.json"}`) |
| `scenarios/practice1.json`, `practice2.json` | Practice runs (25 days) with the events used for practice |
| `history/` | 60 days of past orders, supplier promised vs actual lead times, maintenance history |
| `baseline_client.py` | A deliberately weak example client. Beat it |

Not everything arrives as clean data. **The inbox has free-text messages** (WhatsApp, email, alerts, in English with some Malay): breakdown estimates, ECNs, supplier delays, quality holds, customer changes, rush requests. The structured order book is updated automatically, but stations' repair times, ECN details, supplier delays and quality holds are **only in the messages**. Purchase orders keep showing the original promised date even when the supplier has announced a delay.

### Plan format
```json
{ "day": 7,
  "runs": [ {"order": "O0012", "station": "S1", "qty": 200} ],
  "overtime": {"S2": 60},
  "purchases": [ {"material": "IC-WIFI2", "supplier": "PACIFIC-ASIA", "qty": 1000, "expedite": false} ] }
```
Rules the simulator applies: runs execute in station order each day, so units can flow through several stations on the same day. A run is limited by units available from the previous station, by remaining capacity (after setup), and by material in stock; it is cut down, not rejected. Starting more than 115% of an order's quantity at the first station is not allowed. Scrap is about 0.5% (1% at test) unless a yield event is active. Purchases arrive at the start of the day `lead time` days later. Late penalty is charged every day an order is overdue and not complete.

**Score = total cost** (late penalties + overtime + expedite premium + holding + waste on cancelled orders + obsolete stock at the end). Lower is better.

## 4. Your task

Design and build **one system** that, each day (and whenever something changes), reads the briefing and messages and produces a **re-optimised production plan and replenishment plan**, with explanations. You decide how to split the work between an optimiser or rules (code) and AI (language models, forecasting, agents). Justify the split.

Minimum scope:
1. **Understand the changes:** turn the free-text messages into structured facts (which station, how long, which ECN, which supplier window) and handle vague or uncertain ones.
2. **Forecast and replenish:** predict material needs from open orders, expected new orders (use `history/`), BOM changes and supplier reliability; decide what to buy now.
3. **Re-plan production** each day for the stations each product actually uses: sequencing, overtime, changeovers, feeding downstream stations.
4. **Explain** each plan and each change in plain words ("S2 is down for about 2.5 days, so GW300 order O0123 will be late unless ..."), and flag decisions a human should approve.
5. **Replan fast** when a message arrives mid-day. State your target response time and show it.

## 4b. Planner visibility (you build this)

The simulator has **no screens**. A planner cannot run a factory from JSON, so you must decide what to show and build it yourself, in any technology (web page, dashboard, notebook, spreadsheet export). Your view must let a planner see, at a glance and after every change:

1. **Material needs:** what each material is needed for over the coming days, what is in stock, what is on order and when it will really arrive (including supplier delays from the messages), where shortages will happen, and what you have decided to buy.
2. **Job order queue for production:** open orders by due date and priority, how far each has progressed through its stations, which are at risk of being late and why, and what is planned for tomorrow at each station.
3. **Machine running status:** which stations are up, degraded or down, the estimated return to service, the capacity left today and over the next days, and overtime in use.
4. **What changed and why:** new, rush and changed orders, breakdowns, ECNs and supplier delays since the last plan, with the effect on the plan.

Expected behaviour: the view updates when new events arrive, flags decisions that need a human, and lets the planner see the **before and after** of a re-plan. Choose the layout, charts and level of detail yourself, and be ready to explain why a planner needs each element. Include it in your design document and your live demo.

## 5. Also required

- **Security:** access control, secrets, protection against **prompt injection** (messages can contain hostile instructions), validation of every plan before it is sent.
- **Load management:** many planners and many events at once; queueing, caching, timeouts, graceful fallback (for example the baseline rule if the AI is down).
- **AI harness:** prompts, tool calls, structured output with validation, guardrails, retries, tracing, prompt versioning.
- **Evaluation report:** your own tests on practice scenarios (and ones you create), with measures: total cost, on-time %, shortages, correctness of message parsing, replan time, hallucinations; error analysis.
- **Cost estimation per run:** tokens and money for your chosen model(s) per day, per 25-day scenario, and per month in production.

## 6. Hand in
Code, run instructions, design document (users, flow, architecture, AI versus code, human approval), your planner visibility screens (section 4b), security/load/harness notes, evaluation report, cost estimate, and a live run on a scenario you have not seen.

## Time and practice controls

By default the simulator is **manual**: a day advances only when you `POST /plan`. To test your views and planner without waiting, you can let time run by itself and trigger events yourself.

| Setting | How |
| --- | --- |
| Auto clock | env `MODE=auto` and `DAY_SECONDS=<real seconds per simulated day>` (e.g. `1800` = 30 min, `3600` = 1 hour, `5` for fast tests). Minimum 2. |
| Change at runtime | `POST /clock` with `{"mode":"auto","day_seconds":10,"paused":false}`; `GET /clock` shows the day and seconds left |
| Skip the current day | `POST /clock/skip` (runs your submitted plan, or idle if none) |
| Trigger an event now | `POST /inject` with one event (examples below); it appears in the next `/briefing` |
| Live notifications | `GET /events/stream` (server-sent events): `day_started`, `plan_missed`, `event_injected`, `clock`, `reset`. Use it to refresh your own views. |

In auto mode `POST /plan` is stored and runs when the day ends (one plan per day; use `?dry_run=1` to test freely). If no plan arrives, the factory runs idle that day and you pay for it.

Inject examples:
```
{"type":"new_order","order":{"id":"RUSH1","product":"SA700","qty":50,"due":9}}
{"type":"breakdown","station":"S2","loss":{"7":240},"message":{"text":"S2 pump failed","from":"maintenance","channel":"email"}}
```
Other types: `change_order`, `supplier_delay`, `bom_change`, `yield_drop`, `quality_hold`. These controls need `ALLOW_RESET=1` (practice only). The test day runs with them off.

## Quick start
```
pip install flask
python app/server.py            # http://localhost:8090
python baseline_client.py       # in another terminal
```
or `docker compose up --build`.
