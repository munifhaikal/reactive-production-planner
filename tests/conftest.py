"""Shared pytest fixtures: spawns an isolated factory-sim instance on a free random port."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Iterator

import pytest

CAPSTONE_ROOT = Path(__file__).resolve().parent.parent
if str(CAPSTONE_ROOT) not in sys.path:
    sys.path.insert(0, str(CAPSTONE_ROOT))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/briefing", timeout=1.0) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"Simulator at {url} failed to start")


@pytest.fixture
def sim_server(request: pytest.FixtureRequest) -> Iterator[str]:
    """Start a fresh simulator on practice1.json in manual mode on a random port."""
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["PORT"] = str(port)
    env["SCENARIO"] = str(CAPSTONE_ROOT / "factory-sim" / "scenarios" / "practice1.json")
    env["MODE"] = "manual"
    env["ALLOW_RESET"] = "1" if getattr(request, "param", True) else "0"
    proc = subprocess.Popen(
        [sys.executable, str(CAPSTONE_ROOT / "factory-sim" / "app" / "server.py")],
        cwd=str(CAPSTONE_ROOT / "factory-sim"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        _wait_ready(url)
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
