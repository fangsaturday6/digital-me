"""发现独立的 WorkBuddy Code CLI，登录由本人在官方终端里完成。"""
import json
import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import oslib

SYSTEM_BINS = (Path("/opt/homebrew/bin"), Path("/usr/local/bin"))
PACKAGE = "@tencent-ai/codebuddy-code"
STATUS_ENV = {
    "PATH", "HOME", "USER", "LANG", "LC_ALL", "SHELL", "TMPDIR", "TEMP", "TMP", "USERPROFILE",
    "LOCALAPPDATA", "APPDATA", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "PROGRAMFILES",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
}


def _bins():
    home = Path.home()
    if oslib.WIN:
        yield home / ".local/bin"
        yield Path(os.environ.get("APPDATA") or home / "AppData/Roaming") / "npm"
        return
    yield home / ".local/bin"
    yield home / ".npm-global/bin"
    yield home / ".codebuddy/bin"
    yield from SYSTEM_BINS
    yield from sorted((home / ".nvm/versions/node").glob("*/bin"), reverse=True)


def _paths(name):
    found = shutil.which(name)
    if found and os.path.isabs(found):
        yield Path(found)
    suffixes = (".exe", ".cmd") if oslib.WIN else ("",)
    for folder in _bins():
        for suffix in suffixes:
            path = folder / (name + suffix)
            if path.is_absolute() and path.is_file() and os.access(path, os.X_OK):
                yield path


def _entry(path):
    """npm 的脚本直接交给 node，避免 launchd 找不到解释器或 Windows cmd 改写参数。"""
    if oslib.WIN:
        if path.suffix.lower() == ".exe":
            return [str(path)]
        path = path.parent / "node_modules" / PACKAGE / "bin/codebuddy"
        if not path.is_file():
            return []
    else:
        try:
            with path.open("rb") as f:
                first = f.readline(128)
        except OSError:
            return []
        if not (first.startswith(b"#!") and b"node" in first):
            return [str(path)]
    node = next(_paths("node"), None)
    return [str(node), str(path)] if node else []


def command():
    """返回可以直接追加 CLI 参数的 argv，未安装返回空列表。"""
    return next((argv for p in _paths("codebuddy") if (argv := _entry(p))), [])


def exe():
    argv = command()
    return argv[-1] if argv else None


def _state(output):
    # 初始化应答可能含有账号和凭证，仅判断是否有活动会话，不记录或返回原文。
    for line in output.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict) or msg.get("type") != "control_response":
            continue
        result = msg.get("response")
        if not isinstance(result, dict) or result.get("request_id") != "me-status" or result.get("subtype") != "success":
            continue
        data = result.get("response")
        if isinstance(data, dict) and "account" in data:
            if data["account"] is None:
                return "out"
            if isinstance(data["account"], dict) and data["account"]:
                return "ok"
    return "unknown"


def status(run=subprocess.run):
    """没有 auth status 子命令。只做 SDK 初始化，不发送任何用户消息或消耗推理额度。"""
    argv = command()
    if not argv:
        return "missing"
    args = [*argv, "-p", "--verbose", "--output-format", "stream-json", "--input-format", "stream-json",
            "--no-session-persistence", "--tools", "", "--setting-sources", "", "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}']
    request = {"type": "control_request", "request_id": "me-status", "request": {"subtype": "initialize"}}
    env = {k: v for k, v in os.environ.items() if k.upper() in STATUS_ENV}
    try:
        with tempfile.TemporaryDirectory() as cwd:
            result = run(args, cwd=cwd, env=env, timeout=4, input=json.dumps(request) + "\n", text=True,
                         encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         **oslib.quiet())
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return _state(result.stdout or "") if result.returncode == 0 else "unknown"


_INSTALL = f"""umask 077
lock="$HOME/.me-workbuddy-install.lock"
zmodload zsh/system && : >> "$lock" || exit 1
zsystem flock -f lockfd -t 0 "$lock" 2>/dev/null || {{ echo 'WorkBuddy 正在安装，请等上一个终端完成。'; exit 1; }}
command -v npm >/dev/null || export PATH="$PATH:$HOME/.local/bin:$HOME/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin"
if ! command -v codebuddy >/dev/null; then
    command -v npm >/dev/null || {{ echo '请先安装 Node.js 和 npm，再试一次。'; exit 1; }}
    npm install -g {PACKAGE} || exit 1
    rehash
    command -v codebuddy >/dev/null || export PATH="$(npm prefix -g)/bin:$PATH"
fi
zsystem flock -u "$lockfd" || exit 1
codebuddy"""


def _script(argv):
    if oslib.WIN:
        cmd = " ".join('"' + part.replace("%", "%%") + '"' for part in argv) if argv else (
            f"call npm install -g {PACKAGE} && call codebuddy")
        return f"@echo off\r\nsetlocal DisableDelayedExpansion\r\nchcp 65001 >nul\r\n{cmd}\r\npause\r\n"
    cmd = shlex.join(argv) if argv else _INSTALL
    return "#!/bin/zsh -l\n" + cmd + "\n"


def setup(cfg, popen=subprocess.Popen):
    """仅在用户点击安装或登录时打开官方 CLI。"""
    try:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        path = cfg.data_dir / ("setup-workbuddy.cmd" if oslib.WIN else "setup-workbuddy.command")
        with tempfile.TemporaryDirectory(dir=cfg.data_dir) as tmp:
            script = Path(tmp) / path.name
            script.write_text(_script(command()), encoding="utf-8", newline="")
            script.chmod(0o700)
            script.replace(path)
        popen(["cmd", "/d", "/c", "start", "", str(path)] if oslib.WIN else ["open", str(path)], stdin=subprocess.DEVNULL)
    except OSError:
        return {"ok": False, "error": "终端没打开"}
    return {"ok": True}
