"""办理对话的两种浏览器（DESIGN Q50）。

平时的 Chrome：claude --chrome，要短期登录（长期令牌没这个权限）；ready() 看短期登录在不在。
专用窗口：单独一份资料的 Chrome，Playwright MCP 连上去，不靠 Claude 登录；窗口一直开着，登录状态跨轮次保留。"""
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

PORT = 9333
NAME = "browser"   # MCP 服务名，工具前缀 mcp__browser__
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
HOME = Path.home() / ".config" / "me" / "chrome"
_ready = {"at": 0.0, "ok": False}


def ready(env, run=subprocess.run, now=time.time):
    """短期登录能不能用；查一次管 5 分钟。"""
    if now() - _ready["at"] > 300:
        try:
            r = run(["claude", "auth", "status"], capture_output=True, text=True, timeout=30, env=env)
            ok = bool(json.loads(r.stdout).get("loggedIn"))
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            ok = False
        _ready.update(at=now(), ok=ok)
    return _ready["ok"]


def not_ready(now=time.time):
    """刚试过登录不上：10 分钟内不再试。"""
    _ready.update(at=now() + 300, ok=False)


def mcp(work, root=None):
    """专用窗口的 MCP 配置；本机没有 @playwright/mcp 就返回空。"""
    root = Path(root or Path.home() / ".npm" / "_npx")
    found = sorted(root.glob("*/node_modules/@playwright/mcp/cli.js"), key=lambda p: p.stat().st_mtime)
    if not found or not os.path.exists(CHROME):
        return {}
    return {NAME: {"command": "node", "args": [str(found[-1]), "--cdp-endpoint", f"http://127.0.0.1:{PORT}",
                                               "--output-dir", str(Path(work) / "浏览器")]}}


def up():
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://127.0.0.1:{PORT}/json/version", timeout=3) as r:
            return r.status == 200
    except OSError:
        return False


def ensure(popen=subprocess.Popen, is_up=up, sleep=time.sleep):
    """专用窗口没开就开一个，等它能连。"""
    if is_up():
        return True
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    popen([CHROME, f"--user-data-dir={HOME}", f"--remote-debugging-port={PORT}", "--remote-debugging-address=127.0.0.1",
           "--no-first-run", "--no-default-browser-check", "about:blank"], stdin=subprocess.DEVNULL,
          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(40):
        sleep(0.5)
        if is_up():
            return True
    return False
