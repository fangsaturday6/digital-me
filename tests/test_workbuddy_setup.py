"""WorkBuddy CLI 的检测不应发起模型请求或读到 me 工作目录。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core import workbuddy_setup as wb


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "Test User"
    root.mkdir()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("USERPROFILE", str(root))
    monkeypatch.setenv("PATH", str(root / "bin"))
    monkeypatch.setattr(wb, "SYSTEM_BINS", ())
    return root


def executable(p, script="exit 0"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("#!/bin/sh\n" + script + "\n")
    p.chmod(0o700)
    return str(p)


def script(cfg):
    opened = []
    assert wb.setup(cfg, lambda args, **kw: opened.append(args)) == {"ok": True}
    return Path(opened[0][-1])


def test_missing(home):
    assert wb.exe() is None and wb.command() == []
    assert wb.status(lambda *a, **k: pytest.fail("no CLI")) == "missing"


@pytest.mark.skipif(os.name == "nt", reason="POSIX npm")
def test_launchd_finds_npm_and_node_outside_path(home):
    entry = home / ".npm-global/bin/codebuddy"
    entry.parent.mkdir(parents=True)
    entry.write_text("#!/usr/bin/env node\n")
    entry.chmod(0o700)
    assert wb.command() == []
    node = executable(home / ".local/bin/node")
    assert wb.exe() == str(entry)
    assert wb.command() == [node, str(entry)]


def test_win_npm_shim_does_not_process_arguments(home, monkeypatch):
    monkeypatch.setattr(wb.oslib, "WIN", True)
    shim = executable(home / "bin/codebuddy.cmd")
    node = executable(home / "bin/node.exe")
    monkeypatch.setattr(wb.shutil, "which", lambda n: shim if n == "codebuddy" else node)
    assert wb.command() == []
    entry = executable(home / "bin/node_modules/@tencent-ai/codebuddy-code/bin/codebuddy")
    assert wb.command() == [node, entry]


@pytest.mark.parametrize("account, state", [(None, "out"), ({"nickname": "a", "token": "never-return-me"}, "ok")])
def test_status_only_initializes(account, state, monkeypatch, capsys):
    monkeypatch.setattr(wb, "command", lambda: ["/tool"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "wrong")
    monkeypatch.setenv("CODEBUDDY_API_KEY", "wrong")
    monkeypatch.setenv("WAS_API_KEY", "wrong")
    def run(args, **kw):
        assert args[0] == "/tool" and "--no-session-persistence" in args
        assert args[args.index("--tools") + 1] == ""
        assert "--strict-mcp-config" in args and "--setting-sources" in args
        assert not list(Path(kw["cwd"]).iterdir())
        assert "ANTHROPIC_API_KEY" not in kw["env"] and "CODEBUDDY_API_KEY" not in kw["env"]
        assert "WAS_API_KEY" not in kw["env"]
        req = json.loads(kw["input"])
        assert req["type"] == "control_request" and req["request"] == {"subtype": "initialize"}
        result = {"subtype": "success", "request_id": req["request_id"], "response": {"account": account}}
        return subprocess.CompletedProcess(args, 0, json.dumps({"type": "control_response", "response": result}))
    assert wb.status(run) == state
    assert "never-return-me" not in str(capsys.readouterr())


def test_status_unrecognized_or_timeout_is_not_login_failure(monkeypatch):
    monkeypatch.setattr(wb, "command", lambda: ["/tool"])
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("cli", 1)
    assert wb.status(timeout) == "unknown"
    for stdout in ("not json", "null", '{"type":"control_response","response":{}}'):
        assert wb.status(lambda *a, out=stdout, **k: subprocess.CompletedProcess([], 0, out)) == "unknown"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Terminal")
def test_install_then_login_uses_terminal(cfg, home):
    executable(home / "bin/npm", 'echo "$*" >> "$HOME/log"\n/bin/mv "$HOME/bin/ready" "$HOME/bin/codebuddy"')
    executable(home / "bin/ready", 'echo "login $*" >> "$HOME/log"')
    setup = script(cfg)
    assert setup.stat().st_mode & 0o777 == 0o700
    for _ in range(2):
        subprocess.run(["/bin/zsh", "-f", setup], timeout=5, check=True, cwd=home)
    assert (home / "log").read_text().splitlines() == ["install -g @tencent-ai/codebuddy-code", "login ", "login "]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Terminal")
def test_login_uses_exact_path_and_no_shell_interpolation(cfg, home, monkeypatch):
    cli = executable(home / "bin $(touch BAD)/codebuddy", 'echo launched >> "$HOME/log"')
    monkeypatch.setenv("PATH", str(Path(cli).parent) + ":/usr/bin:/bin")
    setup = script(cfg)
    assert "npm install" not in setup.read_text()
    subprocess.run(["/bin/zsh", "-f", setup], check=True, timeout=5, cwd=home)
    assert not (home / "BAD").exists() and (home / "log").read_text() == "launched\n"


def test_open_failure_safe(cfg, home):
    def bad(*args, **kw):
        raise OSError("private")
    assert wb.setup(cfg, bad) == {"ok": False, "error": "终端没打开"}


def test_win_login_script_quotes_paths(cfg, monkeypatch):
    monkeypatch.setattr(wb.oslib, "WIN", True)
    monkeypatch.setattr(wb, "command", lambda: ["C:/Bob & Co/node.exe", "C:/%USER%/entry"])
    setup = script(cfg)
    assert setup.suffix == ".cmd"
    assert '"C:/Bob & Co/node.exe" "C:/%%USER%%/entry"' in setup.read_text()
    assert "call npm install -g @tencent-ai/codebuddy-code && call codebuddy" in wb._script([])


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink")
def test_mac_setup_does_not_overwrite_symlink(cfg, home):
    cfg.data_dir.mkdir(parents=True)
    victim = home / "other"
    victim.write_text("private")
    (cfg.data_dir / "setup-workbuddy.command").symlink_to(victim)
    script(cfg)
    assert victim.read_text() == "private"
