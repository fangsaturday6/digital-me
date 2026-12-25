"""macOS 从启动台打开，后台没有交互式终端的 PATH。"""
import subprocess
import sys
from pathlib import Path

import pytest

from core import codex, engine, llm

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS 终端和应用包")


def executable(path, script):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + script + "\n")
    path.chmod(0o700)
    return str(path)


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "Test User"
    monkeypatch.setattr(codex, "MAC_APPS", tmp_path / "Applications")
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("PATH", str(root / "bin"))
    monkeypatch.setattr(llm, "exe", lambda: None)
    return root


def setup_script(cfg):
    opened = []
    assert engine.setup(cfg, {"engine": "codex"}, lambda args, **kw: opened.append(args))["ok"]
    return Path(opened[0][-1])


def test_launchd_discovers_user_npm_and_uses_same_login(cfg, home):
    cli = executable(home / ".npm-global/bin/codex", 'test "$1" = --version || test "$*" = "login status"')
    assert engine.to_json(cfg)["states"]["codex"] == "ok"
    assert codex.exe() == cli
    script = setup_script(cfg).read_text()
    assert cli in script and "npm install" not in script


def test_broken_wrapper_falls_back_to_desktop_without_node(cfg, home):
    executable(home / "bin/codex", "exit 1")
    cli = executable(home / "Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
                     'test "$1" = --version')
    assert codex.exe() == cli
    assert engine.to_json(cfg)["states"]["codex"] == "out"
    assert cli in setup_script(cfg).read_text()


def test_working_path_wins_and_login_path_is_literal(cfg, home, monkeypatch):
    directory = home / "bin $(touch BAD)"
    monkeypatch.setenv("PATH", str(directory) + ":/usr/bin:/bin")
    cli = executable(directory / "codex", 'test "$1" = --version || test "$*" = login')
    assert codex.exe() == cli
    r = subprocess.run(["/bin/zsh", "-f", setup_script(cfg)], cwd=home, timeout=5, check=False)
    assert not (home / "BAD").exists() and r.returncode == 0


def test_parallel_install_only_runs_npm_once_and_keeps_login(cfg, home, monkeypatch):
    monkeypatch.setattr(engine, "_exe", lambda which: None)
    executable(home / "bin/npm", 'echo install >> "$HOME/calls"\necho started\nread answer\n'
               '/bin/mv "$HOME/bin/ready" "$HOME/bin/codex"')
    executable(home / "bin/ready", 'test "$*" = "login status" || test "$1" = --version || echo login >> "$HOME/calls"')
    cmd = ["/bin/zsh", "-f", setup_script(cfg)]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as first:
        try:
            assert any(line.strip() == "started" for line in first.stdout)
            second = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False)
            assert "正在安装" in second.stdout + second.stderr
        finally:
            first.communicate("done\n", timeout=5)
    assert first.returncode == 0 and (home / "calls").read_text() == "install\n"
    subprocess.run(cmd, stdin=subprocess.DEVNULL, timeout=5, check=True)
    assert (home / "calls").read_text() == "install\n"


def test_npm_native_binary_when_launchd_has_no_node(home):
    package = home / ".npm-global/lib/node_modules/@openai/codex"
    wrapper = executable(package / "bin/codex.js", "exit 127")
    link = home / ".npm-global/bin/codex"
    link.parent.mkdir(parents=True)
    link.symlink_to(wrapper)
    binary = executable(package / "node_modules/@openai/codex-darwin-arm64/vendor/aarch64-apple-darwin/bin/codex",
                        'test "$1" = --version')
    assert codex.exe() == binary


def test_missing_and_failed_install_can_retry(cfg, home):
    assert engine.to_json(cfg)["states"]["codex"] == "missing"
    executable(home / "bin/npm", "exit 1")
    cmd = ["/bin/zsh", "-f", setup_script(cfg)]
    assert subprocess.run(cmd, check=False, timeout=5).returncode != 0
    executable(home / "bin/npm", '/bin/mv "$HOME/bin/ready" "$HOME/bin/codex"')
    executable(home / "bin/ready", 'test "$1" = --version || test "$*" = login')
    subprocess.run(cmd, check=True, timeout=5)
    assert engine.to_json(cfg)["states"]["codex"] == "out"
