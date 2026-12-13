"""Helpers for START.bat. Standard library only, so it runs before anything is installed."""
from __future__ import annotations

import getpass
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
LOG_DIR = ROOT / "start_logs"
PLACEHOLDER = re.compile(r"^(|your-.*|replace-with-.*|change-this-.*)$", re.I)


class StartError(Exception):
    """A problem the person can fix. The message says how."""


def say(text: str = "") -> None:
    print(text, flush=True)


def uv(*args: str) -> None:
    """Run uv, the tool that installs Python and the packages."""
    exe = os.environ.get("UV_EXE") or shutil.which("uv")
    if not exe:
        raise StartError("uv was not found. Please start this project with START.bat.")
    env = dict(os.environ, UV_LINK_MODE="copy")
    env.pop("VIRTUAL_ENV", None)
    if subprocess.run([exe, *args], cwd=ROOT, env=env).returncode:
        raise StartError("The packages could not be installed. Check the internet connection, then run START.bat again.")


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.strip().startswith("#"):
                values[key.strip()] = value.strip().strip("\"'")
    return values


def set_env(path: Path, values: dict[str, str]) -> None:
    """Change only the given settings and keep every other line as it is."""
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []
    left = dict(values)
    for i, line in enumerate(lines):
        key = line.partition("=")[0].strip()
        if key in left:
            lines[i] = f"{key}={left.pop(key)}"
    lines += [f"{key}={value}" for key, value in left.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ensure_env() -> Path:
    path = ROOT / ".env"
    if not path.exists():
        shutil.copyfile(ROOT / ".env.example", path)
    return path


def unset(value: str | None) -> bool:
    return bool(PLACEHOLDER.match((value or "").strip()))


def check_openai_key(key: str, model: str) -> str:
    """Return an empty string when the key works, otherwise a short reason."""
    request = urllib.request.Request(
        f"https://api.openai.com/v1/models/{model}", headers={"Authorization": f"Bearer {key}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=20):
            return ""
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return "OpenAI did not accept this key."
        if exc.code in (403, 404):
            return f"This key cannot use the model {model}."
        return f"OpenAI answered with error {exc.code}."
    except OSError:
        return "OpenAI could not be reached. Check the internet connection."


def ask_openai_key(model: str, without_key: str) -> str:
    """Ask for a key until it works. Enter skips."""
    say()
    say("This project uses an OpenAI API key (platform.openai.com, API keys).")
    say("Paste your key and press Enter. It stays hidden while you paste, and is saved only in the .env file here.")
    say(f"No key? Just press Enter. {without_key}")
    while True:
        key = (getpass.getpass("OpenAI API key: ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
        if not key:
            say("Continuing without a key. To add one later, run:  START.bat --key")
            return ""
        problem = check_openai_key(key, model)
        if not problem:
            say("The key works.")
            return key
        say(f"{problem} Try again, or press Enter to continue without a key.")


def port_free(port: int) -> bool:
    """True when nothing listens on this port on any local address."""
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            if s.connect_ex((host, port)) == 0:
                return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def pick_port(first: int) -> int:
    for port in range(first, first + 50):
        if port_free(port):
            return port
    raise StartError(f"No free port was found from {first}. Close other programs, then run START.bat again.")


def web_ok(url: str, timeout: float = 3) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status < 400
    except OSError:
        return False


def start_program(name: str, args: list[str], cwd: Path = ROOT, env: dict[str, str] | None = None) -> subprocess.Popen:
    LOG_DIR.mkdir(exist_ok=True)
    log = open(LOG_DIR / f"{name}.log", "w", encoding="utf-8")
    return subprocess.Popen(args, cwd=cwd, env=dict(os.environ, PYTHONUNBUFFERED="1", **(env or {})),
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)


def wait_for(url: str, program: subprocess.Popen, name: str, seconds: int = 120) -> None:
    end = time.time() + seconds
    while time.time() < end:
        if program.poll() is not None:
            break
        if web_ok(url):
            return
        time.sleep(0.5)
    raise StartError(f"{name} did not start. The reason is in {LOG_DIR / (name + '.log')}")


def open_browser(url: str) -> None:
    if not os.environ.get("NO_BROWSER"):
        webbrowser.open(url)


def keep_running(programs: dict[str, subprocess.Popen]) -> None:
    while True:
        for name, program in programs.items():
            if program.poll() is not None:
                raise StartError(f"{name} stopped. The reason is in {LOG_DIR / (name + '.log')}")
        time.sleep(1)


def stop_all(programs: dict[str, subprocess.Popen]) -> None:
    for program in reversed(list(programs.values())):
        if program.poll() is None:
            program.terminate()
            try:
                program.wait(10)
            except subprocess.TimeoutExpired:
                program.kill()


def docker(*args: str, cwd: Path = ROOT, env: dict[str, str] | None = None, quiet: bool = False) -> bool:
    out = subprocess.DEVNULL if quiet else None
    return subprocess.run(["docker", *args], cwd=cwd, env=dict(os.environ, **(env or {})),
                          stdin=subprocess.DEVNULL, stdout=out, stderr=out).returncode == 0


def ensure_docker() -> None:
    if not shutil.which("docker"):
        raise StartError("Docker Desktop is needed for the course simulator. Install it from "
                         "https://www.docker.com/products/docker-desktop/ , restart the computer, then run START.bat again.")
    if docker("ps", quiet=True):
        return
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("LOCALAPPDATA", "") + "/Programs"):
        for exe in (Path(base) / "Docker/Docker/Docker Desktop.exe", Path(base) / "DockerDesktop/Docker Desktop.exe"):
            if exe.is_file():
                say("      Starting Docker Desktop. This can take a minute or two...")
                subprocess.Popen([str(exe)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for _ in range(60):
                    time.sleep(3)
                    if docker("ps", quiet=True):
                        return
                break
    raise StartError('Docker is not running. Open Docker Desktop, wait for "Engine running", then run START.bat again.')


def find_folder(names: tuple[str, ...], must_have: tuple[str, ...], what: str) -> Path:
    """Look for the course folder next to this project, otherwise ask for it."""
    def good(folder: Path) -> bool:
        return all((folder / item).exists() for item in must_have)

    for base in (ROOT, ROOT.parent, ROOT.parent.parent):
        for name in names:
            for folder in (base / name, base / name / name):
                if good(folder):
                    return folder.resolve()
    say()
    say(f"The {what} was not found next to this project.")
    say("It is not part of this download. Drag the folder onto this window and press Enter (or type its path).")
    while True:
        say("Course folder: ")
        text = sys.stdin.readline()
        if not text:
            raise StartError(f"The {what} is needed to continue.")
        folder = Path(text.strip().strip("\"'& "))
        if text.strip() and good(folder):
            return folder.resolve()
        for sub in names:
            if text.strip() and good(folder / sub):
                return (folder / sub).resolve()
        say(f"That folder does not contain: {', '.join(must_have)}. Please try another one.")


def run(main) -> None:
    """Run the start steps and turn problems into plain messages."""
    programs: dict[str, subprocess.Popen] = {}
    try:
        main(programs)
        keep_running(programs)
    except KeyboardInterrupt:
        say("\nStopping...")
    except StartError as exc:
        say(f"\nERROR: {exc}")
        stop_all(programs)
        sys.exit(1)
    finally:
        stop_all(programs)
