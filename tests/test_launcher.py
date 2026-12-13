"""START.bat helpers: settings are changed safely and busy ports are skipped."""
import importlib.util
import socket
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("launcher_common", ROOT / "launcher" / "common.py")
common = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(common)


def test_set_env_changes_only_the_given_settings(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# a comment\nKEEP=1\nCHANGE=old\n", encoding="utf-8")
    common.set_env(env, {"CHANGE": "new", "ADDED": "x"})
    assert env.read_text(encoding="utf-8") == "# a comment\nKEEP=1\nCHANGE=new\nADDED=x\n"


def test_placeholders_count_as_not_set():
    assert all(common.unset(v) for v in (None, "", "your-api-key-here", "replace-with-random-secret",
                                         "change-this-to-a-random-secret-string"))
    assert not common.unset("a-real-value")


def test_pick_port_skips_a_busy_port():
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        assert common.pick_port(port) > port


def test_start_bat_uses_windows_line_ends():
    data = (ROOT / "START.bat").read_bytes()
    assert data.count(b"\r\n") == data.count(b"\n") > 0
