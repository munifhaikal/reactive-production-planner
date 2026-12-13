"""One-step start for the factory simulator and the planner. Run it with START.bat."""
from __future__ import annotations

import secrets
import sys
import time
from urllib.parse import urlparse

from common import (PYTHON, ROOT, StartError, ask_openai_key, ensure_env, open_browser, pick_port, read_env, run, say,
                    set_env, start_program, unset, uv, wait_for, web_ok)

MODEL = "gpt-6-luna"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def settings() -> dict[str, str]:
    first_time = not (ROOT / ".env").exists()
    path = ensure_env()
    env = read_env(path)
    if unset(env.get("SESSION_SECRET")):
        set_env(path, {"SESSION_SECRET": secrets.token_urlsafe(48)})
    if first_time or "--key" in sys.argv:
        key = ask_openai_key(MODEL, "The planner then reads messages with simple rules instead of AI.")
        if key:
            set_env(path, {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": key, "OPENAI_MODEL": MODEL})
    return read_env(path)


def main(programs) -> None:
    say("[1/3] Installing what the planner needs (the first time takes a minute)...")
    uv("sync", "--inexact", "--no-install-project", "--python", "3.12")

    say("[2/3] Checking the settings...")
    env = settings()
    live = env.get("LIVE_MODE", "").lower() in ("1", "true", "yes")
    sim_url = env.get("SIM_URL") or "http://localhost:8090"
    extra = {}
    if urlparse(sim_url).hostname in LOCAL_HOSTS:
        say("[3/3] Starting the factory simulator and the planner...")
        port = pick_port(urlparse(sim_url).port or 8090)
        sim_url = f"http://127.0.0.1:{port}"
        simulator = {"PORT": str(port)}
        if live:
            simulator["ALLOW_RESET"] = "0"
        programs["simulator"] = start_program("simulator", [str(PYTHON), "app/server.py"], ROOT / "factory-sim", simulator)
        wait_for(f"{sim_url}/master", programs["simulator"], "simulator")
        # This simulator always begins at Day 1, so the planner begins with an empty database too.
        (ROOT / "data").mkdir(exist_ok=True)
        extra["DB_PATH"] = str(ROOT / "data" / time.strftime("planner_%Y%m%d_%H%M%S.db"))
    else:
        say(f"[3/3] Starting the planner with the simulator at {sim_url} ...")
        if not web_ok(f"{sim_url.rstrip('/')}/master", 10):
            raise StartError(f"The simulator at {sim_url} does not answer. Check SIM_URL in the .env file.")

    port = pick_port(8000)
    url = f"http://127.0.0.1:{port}"
    programs["planner"] = start_program(
        "planner", [str(PYTHON), "-m", "uvicorn", "planner.service.app:app", "--host", "127.0.0.1", "--port", str(port)],
        env={"SIM_URL": sim_url, **extra})
    wait_for(f"{url}/login", programs["planner"], "planner")
    open_browser(url)
    say()
    say(f"The planner is running at {url}")
    if live:
        say("Live mode: sign in as approver with LIVE_APPROVER_PASSWORD from the .env file.")
    else:
        say("Sign in with approver / approver123 (or planner / planner123, viewer / viewer123).")
    say("Keep this window open. To stop, close it or press Ctrl+C.")


if __name__ == "__main__":
    run(main)
