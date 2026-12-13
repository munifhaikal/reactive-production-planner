# Kenari Electronics — Reactive Material & Production Planner (Capstone 3)

AI-assisted material replenishment and production scheduling system for **Kenari Electronics Sdn Bhd** (6 stations `S1`–`S6`, 10 products, 35 materials, 2 suppliers, 25 working days).

> **Important:** The supplied `factory-sim/` directory is completely unmodified. All planner runtime code in `planner/` interacts with the simulator strictly through HTTP/SSE via `planner/sim_client.py` and never reads `factory-sim/scenarios/*.json`.

## Quick start (Windows, one step)

**You need:** Windows 10 or 11 (64-bit), an internet connection for the first start. Nothing else: the factory simulator is included.

1. On the repository page choose **Code**, then **Download ZIP**. Right-click the ZIP, choose **Extract All**, and open the extracted folder. (Or `git clone https://github.com/munifhaikal/reactive-production-planner.git`.)
2. Double-click **`START.bat`**. If Windows shows "Windows protected your PC", click **More info**, then **Run anyway**.
3. Paste your own OpenAI API key and press Enter, or just press Enter to continue without one. The key is saved only in the `.env` file on your computer.
4. Your browser opens the planner. The first start took about a minute on my laptop.

**Sign in** with `approver` / `approver123` (can approve and submit plans), `planner` / `planner123` or `viewer` / `viewer123`. **Try it:** open **Changes & approvals**, approve the large purchase on Day 1, then press **Submit plan** to run the day and move to the next one. Each start begins again at Day 1. Windows may ask about network access for the simulator; the planner works even if you choose Cancel.

Without a key, the planner reads messages with simple rules instead of AI.

**Another scenario or a live run:** set `SIM_URL` in `.env` to the address of the running simulator, then double-click `START.bat`. The planner uses that simulator instead of starting its own. See [section 3](#3-running-live--controls-off-mode-allow_reset0-practice_mode0) for live mode.

- **Stop:** close the window. **Start again:** double-click `START.bat`. Later starts take a few seconds.
- **Add or change the AI key later:** open a terminal in this folder and run `.\START.bat --key`.
- **If something goes wrong:** the window says what to do, and details are in the `start_logs` folder.
- `START.bat` installs Python and the packages by itself (with [uv](https://docs.astral.sh/uv/)) and uses another port if the usual one is busy. To do each step by hand, see sections 1 and 2 below.

---

## Submission materials

| Deliverable | Location |
| --- | --- |
| Runnable application and simulator setup | This README and [planner/](planner/) |
| Architecture, planning methods and screen design | [Design](docs/design.md) |
| Access control, reliability and AI harness | [Operations notes](docs/ops_security_harness.md) |
| Baselines, model evaluation and rehearsal results | [Evaluation report](docs/evaluation.md) |
| Model cost per day, scenario and month | [Cost estimate](docs/cost_estimate.md) |
| Original requirements | [Assignment brief](factory-sim/README.md) |

---

## 1. Prerequisites & Installation (Windows PowerShell)

```powershell
cd <path-to-this-repository>

# Create Python 3.12 virtual environment and install all dependencies
uv venv .venv --python 3.12
uv pip install --python .\.venv\Scripts\python.exe fastapi "uvicorn[standard]" httpx "pydantic>=2.6" pydantic-settings jinja2 python-multipart itsdangerous flask pytest pytest-asyncio google-genai openai python-dotenv

# Alternative: install the project and its dev dependencies from pyproject.toml
uv pip install --python .\.venv\Scripts\python.exe -e ".[dev]"
```

Create `.env` from `.env.example` (never commit `.env`):

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Edit `.env` to set `LLM_PROVIDER` (`gemini`, `openai`, `mock`, or `fallback`) and your API key if using a live LLM (`GEMINI_API_KEY` or `OPENAI_API_KEY`), plus `SESSION_SECRET`.

---

## 2. Running the Simulator & Planner UI

### Terminal 1 — Start Factory Simulator
Manual practice mode (`practice1.json`, practice controls ON):
```powershell
cd factory-sim
..\.venv\Scripts\python.exe app\server.py
```

Auto clock mode (`DAY_SECONDS=10`, `practice2.json`):
```powershell
cd factory-sim
$env:MODE="auto"; $env:DAY_SECONDS="10"; $env:SCENARIO="scenarios/practice2.json"; ..\.venv\Scripts\python.exe app\server.py
```

### Terminal 2 — Start Planner Service & Web UI
```powershell
cd <path-to-this-repository>
.\.venv\Scripts\python.exe -m uvicorn planner.service.app:app --host 127.0.0.1 --port 8000
```

Open **http://127.0.0.1:8000** in a browser. Seeded demo accounts:
- `viewer` / `viewer123` (read-only across V1–V5)
- `planner` / `planner123` (edit/confirm pending facts, trigger replan)
- `approver` / `approver123` (approve/reject flagged decisions, submit plans)

---

## 3. Running Live / Controls-Off Mode (`ALLOW_RESET=0`, `PRACTICE_MODE=0`)

For the live assessment, set `SIM_URL` to the grader's simulator and use its supplied clock and scenario. With `LIVE_MODE=true` and `PRACTICE_MODE=false` in `.env`, `START.bat` starts the planner in live mode; the terminals below do the same by hand. The local simulator command below rehearses the same controls-off setup with the default practice data.

Before starting the planner, set a private random `SESSION_SECRET` of at least 32 characters in `.env`. Set `LIVE_APPROVER_PASSWORD` and the other live role passwords you plan to use (`LIVE_PLANNER_PASSWORD`, `LIVE_VIEWER_PASSWORD`). An unset role password disables that account when practice mode is off. The documented demo passwords work only in practice mode. Use a fresh `DB_PATH` for the assessment so the connection starts without practice approval and submission records.

**Terminal 1 (Simulator):**
```powershell
cd factory-sim
$env:ALLOW_RESET="0"; $env:MODE="auto"; $env:DAY_SECONDS="1800"; ..\.venv\Scripts\python.exe app\server.py
```

**Terminal 2 (Planner):**
```powershell
cd <path-to-this-repository>
$env:PRACTICE_MODE="false"; $env:LIVE_MODE="true"; .\.venv\Scripts\python.exe -m uvicorn planner.service.app:app --host 127.0.0.1 --port 8000
```

When `LIVE_MODE=true` / `PRACTICE_MODE=false`, the client blocks practice mutations and reads the clock embedded in `/briefing`. The app's practice injection route returns HTTP 403.

### Assessment demo

1. Sign in and show the Materials, Order Queue and Machine Status views. Trace a material from its original and revised PO date to the affected order. Open tomorrow's projected sequence to explain which work is expected to move.
2. Open Changes & Approvals after a new message arrives. Show the evidence, the fact inferred from it, the draft comparison, and the displayed replan time.
3. Sign in as approver, review the trade-off for a flagged purchase or overtime action, and submit the current draft. Verify the submission in Changes & Approvals. Manual mode advances immediately. Auto mode accepts a single plan for the end of the day.
4. Show the final score, on-time rate and shortage counts. Use the evaluation report for comparisons with the starter client and the saved extraction results.

---

## 4. Running Benchmarks, Extraction Eval & Tests

```powershell
# Full unit, integration, security, and concurrency test suite
.\.venv\Scripts\python.exe -m pytest -q

# Baseline vs Planner ablation benchmarks (saves JSON to eval/results/)
.\.venv\Scripts\python.exe eval\run_benchmark.py --client baseline --scenarios practice1.json practice2.json
.\.venv\Scripts\python.exe eval\run_benchmark.py --client planner-no-msg --scenarios practice1.json practice2.json
.\.venv\Scripts\python.exe eval\run_benchmark.py --client planner-fallback --scenarios practice1.json practice2.json
.\.venv\Scripts\python.exe eval\run_benchmark.py --client planner-full --scenarios practice1.json practice2.json
# real LLM from .env (LLM_PROVIDER=openai)
.\.venv\Scripts\python.exe eval\run_benchmark.py --client planner-live --scenarios practice1.json practice2.json

# Regenerate evaluation comparison table from saved results
.\.venv\Scripts\python.exe eval\report.py

# Extraction accuracy & prompt-injection fixture eval
.\.venv\Scripts\python.exe eval\extraction_eval.py --mode live --fixtures eval\fixtures\messages.jsonl
.\.venv\Scripts\python.exe eval\extraction_eval.py --mode live --fixtures eval\fixtures\heldout_messages.jsonl

# Load, concurrency & replan timing eval (p50/p95/max)
.\.venv\Scripts\python.exe eval\load_timing_eval.py

# Rehearse all 25 days on a new local simulator with practice controls disabled
.\.venv\Scripts\python.exe eval\run_benchmark.py --client planner-full --controls-off --mode auto --day-seconds 4 --scenarios practice2.json
```

---

## AI assistance
I used AI tools to assist my work on this project. I used Claude to help with planning, tracking progress and writing documentation. I used Antigravity as a coding assistant during development. I then used Claude again to help review the full flow and suggest fixes and improvements.
