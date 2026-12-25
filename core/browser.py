"""办理对话的两种浏览器（DESIGN Q50）。

平时的 Chrome：claude --chrome，要短期登录（长期令牌没这个权限）；ready() 看短期登录在不在。
专用窗口：单独一份资料的 Chrome，Playwright MCP 连上去，不靠 Claude 登录；窗口一直开着，登录状态跨轮次保留。"""
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

from . import cdp, llm, oslib

PORT = 9333
NAME = "browser"   # MCP 服务名，工具前缀 mcp__browser__



def _chrome():
    """本机的 Chrome；Windows 上没有 Chrome 就用自带的 Edge，用法一样。"""
    if not oslib.WIN:
        return "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    for tail in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe"):
        for r in roots:
            if r and os.path.exists(os.path.join(r, tail)):
                return os.path.join(r, tail)
    return ""


CHROME = _chrome()
HOME = Path.home() / ".config" / "me" / "chrome"
_ready = {"at": 0.0, "ok": False}


def ready(env, run=subprocess.run, now=time.time):
    """短期登录能不能用；查一次管 5 分钟。"""
    if now() - _ready["at"] > 300:
        try:
            r = run([llm.exe() or "claude", "auth", "status"], capture_output=True, text=True, timeout=30, env=env)
            ok = bool(json.loads(r.stdout).get("loggedIn"))
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            ok = False
        _ready.update(at=now(), ok=ok)
    return _ready["ok"]


def not_ready(now=time.time):
    """刚试过登录不上：10 分钟内不再试。"""
    _ready.update(at=now() + 300, ok=False)


def mcp(work, root=None):
    """专用窗口的 MCP 配置；先用安装包里带的 @playwright/mcp，再找本机 npx 装过的，都没有就返回空。"""
    ours = Path(__file__).resolve().parent.parent / "runtime"      # 安装包里带的（packaging/）
    cache = Path(os.environ.get("LOCALAPPDATA", "")) / "npm-cache" if oslib.WIN else Path.home() / ".npm"
    found = [] if root else [p for p in [ours / "node_modules/@playwright/mcp/cli.js"] if p.exists()]
    found = found or sorted(Path(root or cache / "_npx").glob("*/node_modules/@playwright/mcp/cli.js"), key=lambda p: p.stat().st_mtime)
    node = ours / "node.exe"
    if not found or not os.path.exists(CHROME):
        return {}
    return {NAME: {"command": str(node) if node.exists() else "node", "args": [str(found[-1]), "--cdp-endpoint", f"http://127.0.0.1:{PORT}",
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
          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **oslib.detached())
    for _ in range(40):
        sleep(0.5)
        if is_up():
            return True
    return False


def show():
    """本人点了显示才把窗口拉到前台，正常办事时不反复抢焦点。"""
    try:
        if not ensure():
            return False
        cdp.activate(PORT)
        return oslib.activate_chrome(HOME)
    except (OSError, ValueError, cdp.CDPError, subprocess.SubprocessError):
        return False
