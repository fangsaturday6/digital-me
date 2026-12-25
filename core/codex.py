"""用本机的 Codex 干活（DESIGN Q71）：CodexClient 和 claude_agent_sdk 的 ClaudeSDKClient 同一套接口、收发同样的消息，
分拣、办理、整理记忆不用知道背后是谁。

走 `codex app-server`（stdio 上一行一个 JSON）。Codex 自带的命令行、插件、子任务和它自己配的 MCP 全关掉，
只给 me 的工具（dynamicTools），所以每一步都先过调用方给的 PreToolUse 闸门，和 Claude 那边是同一道。
命令用 `command/exec` 跑在 Codex 的沙箱里：禁读目录（密钥、别人的库）在系统层就读不到，默认不联网。
工具名不能以 mcp__ 开头（Codex 保留），发过去时去掉这个前缀，收回来再补上。"""
import asyncio
import base64
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import mcp
from claude_agent_sdk import (AssistantMessage, ResultMessage, SystemMessage, TextBlock, ToolResultBlock, ToolUseBlock,
                              UserMessage)

from . import llm, oslib

OFF = ("shell_tool", "unified_exec", "apps", "plugins", "memories", "multi_agent", "browser_use", "browser_use_external",
       "computer_use", "in_app_browser", "image_generation", "hooks", "tool_suggest", "goals")
START_TIMEOUT = 90
CMD_TIMEOUT = 600
OUT_MAX = 30_000
LINE_MAX = 64 * 1024 * 1024     # 一行一个 JSON，带图片时很长
MCP_START = 60
CACHES = ("~/.cache", "~/.npm", "~/Library/Caches")
LOGIN = "Codex 没登录上，在终端里运行 codex login"
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


class CodexError(RuntimeError):
    pass


MAC_APPS = Path("/Applications")


def _mac_paths(got):
    home = Path.home()
    bundles = ("ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
               "Codex.app/Contents/Resources/codex")
    paths = [*(root / app for root in (home / "Applications", MAC_APPS) for app in bundles),
             home / ".npm-global/bin/codex", home / ".local/bin/codex"]
    for path in dict.fromkeys([Path(got), *paths] if got else paths):
        yield path
        # npm 链接指向 JS，后台找不到 node 时可以直接运行同一个包内的程序。
        if path.is_symlink():
            target = Path(os.path.realpath(path))
            if target.parts[-4:] == ("@openai", "codex", "bin", "codex.js"):
                yield from target.parents[1].glob("node_modules/@openai/codex-darwin-*/vendor/*-apple-darwin/bin/codex")


def _mac_exe(got):
    """launchd 没有终端的 PATH。npm 入口也可能还在下载平台包，先确认能启动。"""
    for path in _mac_paths(got):
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        try:
            r = subprocess.run([path, "--version"], timeout=5, check=False, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            return str(path)
    return None


def exe():
    got = shutil.which("codex")
    if sys.platform == "darwin":
        return _mac_exe(got)
    if oslib.WIN and got and not got.lower().endswith(".exe"):      # npm 装的是 codex.cmd，参数过批处理会变样：用它背后的程序
        found = sorted((Path(got).parent / "node_modules" / "@openai").glob("**/codex.exe"))
        return str(found[0]) if found else None
    return got


# ---------- 给 Codex 的文件、命令、网页工具：名字和参数照 Claude Code，权限规则一份通用 ----------
def _s(props, *req):
    return {"type": "object", "properties": props, "required": list(req)}


STR, INT = {"type": "string"}, {"type": "integer"}
BUILTIN = {
    "Read": ("读文件（文字或图片）。file_path 写绝对路径或相对当前目录的路径。", _s({"file_path": STR, "offset": INT, "limit": INT}, "file_path")),
    "Write": ("写文件，整个覆盖。", _s({"file_path": STR, "content": STR}, "file_path", "content")),
    "Edit": ("改文件：把 old_string 换成 new_string，old_string 要在文件里只出现一次（replace_all 时全换）。",
             _s({"file_path": STR, "old_string": STR, "new_string": STR, "replace_all": {"type": "boolean"}}, "file_path", "old_string", "new_string")),
    "Glob": ("按文件名找文件，如 **/*.md。", _s({"pattern": STR, "path": STR}, "pattern")),
    "Grep": ("在文件内容里找（正则）。path 是目录或文件，glob 限定文件名。", _s({"pattern": STR, "path": STR, "glob": STR}, "pattern")),
    "Bash": ("在当前目录跑一条命令。description 用一句中文大白话写清要做什么。默认不能联网，要联网写 network: true。",
             _s({"command": STR, "description": STR, "network": {"type": "boolean"}}, "command", "description")),
    "WebFetch": ("打开一个网址，返回网页文字。", _s({"url": STR}, "url")),
    "Skill": ("读一个技能的说明，照它做。", _s({"skill": STR}, "skill")),
}


def _path(cwd, p):
    return Path(os.path.join(cwd, os.path.expanduser(str(p or ""))))


def _read(cwd, a):
    p = _path(cwd, a["file_path"])
    if p.suffix.lower() in IMAGES:
        b = base64.b64encode(p.read_bytes()).decode()
        return [{"type": "inputImage", "imageUrl": f"data:{IMAGES[p.suffix.lower()]};base64,{b}"}]
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    at = max(1, int(a.get("offset") or 1))
    got = lines[at - 1:at - 1 + int(a.get("limit") or 2000)]
    return "\n".join(f"{i}\t{x[:2000]}" for i, x in enumerate(got, at)) or "（空文件）"


def _write(cwd, a):
    p = _path(cwd, a["file_path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(a["content"]), encoding="utf-8")
    return "写好了"


def _edit(cwd, a):
    p, old, new = _path(cwd, a["file_path"]), str(a["old_string"]), str(a["new_string"])
    t = p.read_text(encoding="utf-8")
    n = t.count(old) if old else 0
    if not n or (n > 1 and not a.get("replace_all")):
        raise CodexError("没找到 old_string" if not n else f"old_string 出现了 {n} 次，多带几行上下文")
    p.write_text(t.replace(old, new), encoding="utf-8")
    return "改好了"


def _under(p, roots):
    q = os.path.realpath(p)
    return any(q == r or q.startswith(r + os.sep) for r in roots)


def _walk(root, deny):
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in (".git", "node_modules") and not _under(os.path.join(d, x), deny))
        for f in sorted(files):
            p = os.path.join(d, f)
            if not os.path.islink(p) and not _under(p, deny):
                yield Path(p)


def _rel_match(rel, pat):
    rel = rel.replace(os.sep, "/")
    return fnmatch.fnmatch(rel, pat) or (pat.startswith("**/") and fnmatch.fnmatch(rel, pat[3:]))


def _glob(cwd, a, deny=()):
    root = _path(cwd, a.get("path") or ".")
    out = []
    for p in _walk(root, deny):
        if _rel_match(str(p.relative_to(root)), str(a["pattern"])):
            out.append(str(p))
            if len(out) >= 200:
                break
    return "\n".join(out) or "没找到"


def _grep(cwd, a, deny=()):
    root, rx, out = _path(cwd, a.get("path") or "."), re.compile(str(a["pattern"])), []
    for p in [root] if root.is_file() else _walk(root, deny):
        if a.get("glob") and not _rel_match(p.name, str(a["glob"])):
            continue
        try:
            if p.stat().st_size > 5_000_000:
                continue
            text = p.read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                out.append(f"{p}:{i}:{line[:300]}")
                if len(out) >= 200:
                    return "\n".join(out)
    return "\n".join(out) or "没找到"


def _fetch(a):
    from .http import http_bytes
    raw = http_bytes(str(a["url"]), allow=lambda u: u.startswith(("http://", "https://"))).decode("utf-8", "replace")
    raw = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", raw)
    import html
    text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", re.sub(r"(?i)<(br|/p|/div|/li|/tr|/h\d)[^>]*>", "\n", raw)))
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", text)).strip()[:OUT_MAX]


def skills(roots):
    """{名字: (一句说明, SKILL.md)}"""
    out = {}
    for r in roots:
        for f in sorted(Path(r).glob("*/SKILL.md")) if Path(r).is_dir() else []:
            try:
                head = f.read_text(encoding="utf-8")[:4000]
            except (OSError, ValueError):
                continue
            m = re.search(r"^description:\s*(.+)$", head, re.M)
            out[f.parent.name] = ((m.group(1) if m else "").strip().strip("'\"")[:120], f)
    return out


# ---------- app-server ----------
def _toml(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dict):
        return "{" + ",".join(f"{json.dumps(str(k), ensure_ascii=False)}={_toml(x)}" for k, x in v.items()) + "}"
    return json.dumps(v, ensure_ascii=False)


def profiles(write, deny):
    """两份沙箱：me（不联网）、me_net（联网）。整台电脑可读，禁读目录除外；只能写给的目录。"""
    fs = {":root": "read", ":tmpdir": "write", **{str(p): "write" for p in write}, **{str(p): "deny" for p in deny}}
    out = ["-c", 'default_permissions="me"']
    for name, net in (("me", False), ("me_net", True)):
        out += ["-c", f"permissions.{name}.filesystem={_toml(fs)}", "-c", f"permissions.{name}.network={{enabled={_toml(net)}}}"]
    return out


class Server:
    """一个 app-server 子进程：发请求、按 id 等回复；它发来的请求和通知交给 on_request / on_notify。"""

    def __init__(self, args=(), env=None, cwd=None):
        self.args, self.env, self.cwd = list(args), env, cwd
        self.n, self.waiting, self.tasks, self.proc, self.reader = 0, {}, set(), None, None
        self.on_request = self.on_notify = None
        self.closed = False

    async def start(self):
        path = exe()
        if not path:
            raise CodexError("这台电脑没装 Codex")
        cmd = [path, "app-server", *self.args]
        for f in OFF:
            cmd += ["-c", f"features.{f}=false"]
        self.proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.env, cwd=self.cwd, limit=LINE_MAX)
        self.reader = asyncio.create_task(self._read())
        await self.call("initialize", {"clientInfo": {"name": "me", "title": "me", "version": "1"},
                                       "capabilities": {"experimentalApi": True}})
        await self._send({"method": "initialized"})

    async def _send(self, m):
        try:
            self.proc.stdin.write((json.dumps(m, ensure_ascii=False) + "\n").encode())
            await self.proc.stdin.drain()
        except (OSError, AttributeError):
            raise CodexError("Codex 断开了")

    async def call(self, method, params, timeout=START_TIMEOUT):
        if self.closed:
            raise CodexError("Codex 断开了")
        self.n += 1
        i, fut = self.n, asyncio.get_running_loop().create_future()
        self.waiting[i] = fut
        try:
            await self._send({"id": i, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError:
            raise CodexError(f"Codex 没回应：{method}")
        finally:
            self.waiting.pop(i, None)

    async def _read(self):
        try:
            while line := await self.proc.stdout.readline():
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if "method" not in m:
                    fut = self.waiting.get(m.get("id"))
                    if fut and not fut.done():
                        fut.set_exception(CodexError(str(m["error"].get("message")))) if m.get("error") else fut.set_result(m.get("result"))
                elif "id" in m:
                    t = asyncio.create_task(self._answer(m))
                    self.tasks.add(t)
                    t.add_done_callback(self.tasks.discard)
                elif self.on_notify:
                    self.on_notify(m["method"], m.get("params") or {})
        finally:
            self.closed = True
            for fut in list(self.waiting.values()):
                if not fut.done():
                    fut.set_exception(CodexError("Codex 断开了"))
            if self.on_notify:
                self.on_notify("closed", {})

    async def _answer(self, m):
        try:
            r = await self.on_request(m["method"], m.get("params") or {}) if self.on_request else None
        except Exception as e:  # noqa: BLE001
            r = None
            print(f"Codex 请求没处理成 {m['method']}：{type(e).__name__}", flush=True)
        try:
            await self._send({"id": m["id"], "result": r} if r is not None else
                             {"id": m["id"], "error": {"code": -32601, "message": "me 不支持"}})
        except CodexError:
            pass

    async def model(self, want=""):
        """这个账号真能用的模型：点名的在里面就用它，否则用默认的（配置里写的常常账号用不了，实测会直接报 400）。"""
        ms = [x for x in (await self.call("model/list", {}))["data"] if x.get("model")]
        if not ms:
            raise CodexError("这个 Codex 账号没有能用的模型")
        return next((x["model"] for x in ms if want and x["model"] == want), None) or \
            next((x["model"] for x in ms if x.get("isDefault")), ms[0]["model"])

    async def quiet(self):
        """开会话的配置：关掉本人在 Codex 里配的 MCP，不读项目说明。"""
        c = (await self.call("config/read", {"includeLayers": False}))["config"]
        return {**{f"mcp_servers.{k}.enabled": False for k in (c.get("mcp_servers") or {})}, "project_doc_max_bytes": 0}

    async def stop(self):
        for t in list(self.tasks):
            t.cancel()
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.terminate()
                await asyncio.wait_for(self.proc.wait(), 5)
            except TimeoutError:
                self.proc.kill()
            except ProcessLookupError:
                pass
        if self.reader:
            self.reader.cancel()


def _why(err):
    """turn 的 error → 给上层看的一句（带 login / limit 这类字，上层按字认）。"""
    info, msg = (err or {}).get("codexErrorInfo"), str((err or {}).get("message") or "出错了")
    if info == "unauthorized" or re.search(r"\b401\b|not logged in|log in again", msg, re.I):
        return LOGIN + "（login）"
    if info == "usageLimitExceeded":
        return "Codex usage limit"
    return msg[:300]


# ---------- MCP：由 me 连，工具转给 Codex ----------
class Hub:
    """每个 MCP 服务一个任务守着（开和关要在同一个任务里）；连不上的跳过。"""

    def __init__(self, servers, env):
        self.servers, self.env, self.clients, self.tasks, self.status = servers, env, {}, [], {}
        self.end = asyncio.Event()

    def _target(self, c):
        if c.get("type") == "sdk":
            return c["instance"]
        if c.get("url"):
            return c["url"] if not c.get("headers") else None      # 带请求头的远程服务先不支持
        cmd = shutil.which(c["command"], path=self.env.get("PATH")) or c["command"]
        return mcp.stdio_client(mcp.StdioServerParameters(command=cmd, args=c.get("args") or [],
                                                         env={**self.env, **(c.get("env") or {})}), errlog=open(os.devnull, "w"))

    async def _hold(self, name, conf, up):
        try:
            target = self._target(conf)
            if target is None:
                raise CodexError("不支持")
            async with mcp.Client(target) as c:
                tools = (await c.list_tools()).tools
                self.clients[name], self.status[name] = c, "connected"
                up.set_result(tools)
                await self.end.wait()
        except Exception:  # noqa: BLE001
            self.status[name] = "failed"
            if not up.done():
                up.set_result([])
        finally:
            self.clients.pop(name, None)

    async def start(self):
        ups = {}
        for n, c in self.servers.items():
            ups[n] = asyncio.get_running_loop().create_future()
            self.tasks.append(asyncio.create_task(self._hold(n, c, ups[n])))
        out = {}
        await asyncio.wait(ups.values(), timeout=MCP_START) if ups else None
        for n, f in ups.items():
            for t in f.result() if f.done() else []:
                out[f"mcp__{n}__{t.name}"] = (n, t)
        return out

    async def call(self, server, name, args):
        r = await self.clients[server].call_tool(name, args)
        items = []
        for x in r.content:
            if getattr(x, "type", "") == "image":
                items.append({"type": "inputImage", "imageUrl": f"data:{getattr(x, 'mime_type', None) or 'image/png'};base64,{x.data}"})
            elif getattr(x, "text", None) is not None:
                items.append({"type": "inputText", "text": x.text[:OUT_MAX * 2]})
        return items or [{"type": "inputText", "text": "（没有输出）"}], bool(getattr(r, "is_error", False))

    async def stop(self):
        self.end.set()
        if self.tasks:
            _, left = await asyncio.wait(self.tasks, timeout=8)
            for t in left:
                t.cancel()


def outside(name):
    return name[len("mcp__"):] if name.startswith("mcp__") else name


class ToolBridge:
    """Codex 和 WorkBuddy 共用的工作台工具、权限判断及命令沙箱。"""
    stopped = False

    def __init__(self, opts):
        self.o, self.cwd = opts, str(opts.cwd)
        self.hook = opts.hooks["PreToolUse"][0].hooks[0]
        st = json.loads(opts.settings or "{}")
        self.deny = [os.path.realpath(p) for p in self._deny(st)]
        self.memdir = st.get("autoMemoryDirectory") if st.get("autoMemoryEnabled") else ""
        self.srv = self.hub = None
        self.names, self.thread, self.turn, self.model = {}, "", "", ""
        self.q = asyncio.Queue()
        self.t0 = 0

    @staticmethod
    def _deny(st):
        out = []
        for r in (st.get("permissions") or {}).get("deny", []):
            m = re.fullmatch(r"Read\(/(/.+?)(/\*\*)?\)", r)
            if m:
                import glob
                p = oslib.native(m.group(1))
                out += glob.glob(p) if "*" in p else [p]
        return list(dict.fromkeys(out))

    def _system(self, sk, strip_prefix=True):
        s = self.o.system_prompt      # Windows 上是 llm.sysfile 写的文件
        t = (Path(s["path"]).read_text(encoding="utf-8") if isinstance(s, dict) else str(s or ""))
        if strip_prefix:
            t = t.replace("mcp__", "")
        t += "\n\n工具都已经加载好了，直接调用，不用找 ToolSearch；自带的 apply_patch 用不了，改文件用 Write、Edit。"
        if "Skill" in (self.o.tools or []) and sk:
            t += "\n\n可用的技能（用 Skill 读说明）：\n" + "\n".join(f"- {n}：{d}" for n, (d, _) in sk.items())
        if self.memdir:
            try:
                idx = (Path(self.memdir) / "MEMORY.md").read_text(encoding="utf-8")[:25_000]
                t += f"\n\n<记忆索引>\n{idx}\n</记忆索引>"
            except (OSError, ValueError):
                pass
        return t

    async def _tool(self, full, target, args, cid, sub):
        text = lambda s: [{"type": "inputText", "text": str(s)[:OUT_MAX * 2]}]  # noqa: E731
        if not full:
            return text("没有这个工具"), True
        if not target and full in ("Read", "Write", "Edit", "Grep", "Glob"):
            key = "path" if full in ("Grep", "Glob") else "file_path"
            raw = args.get(key, "." if key == "path" else "")
            if not isinstance(raw, str) or not raw or "\x00" in raw or ({"file_path", "path"} - {key}) & args.keys():
                return text("文件路径无效"), True
            path = os.path.realpath(_path(self.cwd, raw))
            if _under(path, self.deny):
                return text("规则不让碰这个"), True
            args = {**args, key: path}
        inp = {"tool_name": full, "tool_input": args, "cwd": self.cwd, **({"agent_id": "sub"} if sub else {})}
        d = ((await self.hook(inp, cid, None)) or {}).get("hookSpecificOutput") or {}
        if self.stopped:
            return text("本人已叫停"), True
        how = d.get("permissionDecision")
        if how == "defer":
            return text(f"{d.get('permissionDecisionReason') or '等本人同意'}：这一步先别做，也别换办法绕过去。停下来说一声在等什么，点了会再叫你。"), True
        if how != "allow":      # 没明说放行的一律不做
            return text(d.get("permissionDecisionReason") or "这一步没放行"), True
        try:
            if target:
                return await self.hub.call(*target, args)
            if full == "Bash":
                return await self._bash(args)
            if full == "Skill":
                n = str(args.get("skill") or "")
                if n not in self.skills:
                    return text("没有这个技能"), True
                f = self.skills[n][1]
                return text(f"技能目录：{f.parent}\n\n" + f.read_text(encoding="utf-8")), False
            fn = {"Read": _read, "Write": _write, "Edit": _edit,
                  "Glob": lambda c, a: _glob(c, a, self.deny), "Grep": lambda c, a: _grep(c, a, self.deny),
                  "WebFetch": lambda c, a: _fetch(a)}[full]
            out = await asyncio.to_thread(fn, self.cwd, args)
            return (out if isinstance(out, list) else text(out)), False
        except Exception as e:  # noqa: BLE001
            return text(f"没做成：{type(e).__name__}: {str(e)[:300]}"), True

    async def _bash(self, a):
        sh = ["powershell", "-NoProfile", "-Command"] if oslib.WIN else ["/bin/bash", "-c"]
        r = await self.srv.call("command/exec", {
            "command": [*sh, str(a.get("command") or "")], "cwd": self.cwd, "timeoutMs": CMD_TIMEOUT * 1000,
            "permissionProfile": "me_net" if a.get("network") is True else "me"}, timeout=CMD_TIMEOUT + 30)
        out = "\n".join(x for x in (r.get("stdout"), r.get("stderr")) if x).strip()
        if len(out) > OUT_MAX:
            out = out[:OUT_MAX // 2] + "\n……中间省略……\n" + out[-OUT_MAX // 2:]
        code = r.get("exitCode")
        return [{"type": "inputText", "text": (out or "（没有输出）") + (f"\n退出码 {code}" if code else "")}], bool(code)


class CodexClient(ToolBridge):
    """接口同 ClaudeSDKClient：connect / query / receive_response / interrupt / disconnect。"""
    engine = "codex"
    ephemeral = False
    model_want = ""        # engine.client 按 config.toml [codex] model 填

    async def connect(self):
        env = {**os.environ, **(self.o.env or {})}
        for k in list(env):      # Claude 的登录不带给 Codex 和它跑的命令
            if k.startswith(("CLAUDE", "ANTHROPIC_")):
                env.pop(k)
        caches = [os.path.expanduser(c) for c in CACHES if os.path.isdir(os.path.expanduser(c))]
        self.srv = Server(profiles([os.path.realpath(self.cwd), *caches], self.deny), env, self.cwd)
        self.srv.on_request, self.srv.on_notify = self._request, self._notify
        self.hub = Hub(self.o.mcp_servers or {}, env)
        try:
            await self.srv.start()
            found = await self.hub.start()
            roots = [Path(p["path"]) / "skills" for p in self.o.plugins or []]
            self.skills = skills(roots) if "Skill" in (self.o.tools or []) else {}
            dyn = []
            for n in self.o.tools or []:
                if n in BUILTIN:
                    self.names[n] = (n, None)
                    dyn.append({"type": "function", "name": n, "description": BUILTIN[n][0], "inputSchema": BUILTIN[n][1]})
            for full, (server, t) in found.items():
                nm = re.sub(r"[^A-Za-z0-9_-]", "_", outside(full))[:64]
                self.names[nm] = (full, (server, t.name))
                dyn.append({"type": "function", "name": nm, "description": str(t.description or t.name)[:4000], "inputSchema": t.input_schema})
            self.model = await self.srv.model(self.model_want)
            conf = {**await self.srv.quiet(), "web_search": "live" if "WebSearch" in (self.o.tools or []) else "disabled"}
            base = {"cwd": self.cwd, "approvalPolicy": "never", "model": self.model, "baseInstructions": self._system(self.skills), "config": conf}
            if self.o.resume:
                r = await self.srv.call("thread/resume", {**base, "threadId": self.o.resume})
            else:
                if self.ephemeral:  # 访客的分拣和记忆整理不进入电脑主人的会话列表
                    base = {**base, "ephemeral": True}
                r = await self.srv.call("thread/start", {**base, "dynamicTools": dyn})
            self.thread = r["thread"]["id"]
        except BaseException:
            await self.disconnect()
            raise
        self.q.put_nowait(SystemMessage(subtype="init", data={
            "model": self.model, "session_id": self.thread, "tools": [v[0] for v in self.names.values()],
            "mcp_servers": [{"name": k, "status": v} for k, v in self.hub.status.items()]}))

    async def query(self, prompt):
        self.t0 = time.time()
        r = await self.srv.call("turn/start", {"threadId": self.thread, "input": [{"type": "text", "text": prompt.replace("mcp__", "")}]})
        self.turn = r["turn"]["id"]

    async def receive_response(self):
        while True:
            m = await self.q.get()
            if m is None:
                return
            yield m
            if isinstance(m, ResultMessage):
                return

    async def interrupt(self):
        if self.turn:
            await self.srv.call("turn/interrupt", {"threadId": self.thread, "turnId": self.turn}, timeout=10)

    async def disconnect(self):
        if self.hub:
            await self.hub.stop()
        if self.srv:
            await self.srv.stop()

    # ---------- 它发来的 ----------
    def _result(self, err=""):
        self.turn = ""
        self.q.put_nowait(ResultMessage(subtype="error_during_execution" if err else "success", is_error=bool(err), result=err or None,
                                        duration_ms=int((time.time() - self.t0) * 1000), duration_api_ms=0, num_turns=1, session_id=self.thread))

    def _notify(self, method, p):
        if method == "closed":
            self.q.put_nowait(None)      # 没有结束信号就断了：上层按「中途断了」处理
            return
        if p.get("threadId") != self.thread:
            return
        if method == "item/completed" and p["item"]["type"] == "agentMessage":
            self.q.put_nowait(AssistantMessage(content=[TextBlock(text=p["item"]["text"])], model=self.model))
        elif method == "item/completed" and p["item"]["type"] == "webSearch":
            self.q.put_nowait(AssistantMessage(content=[ToolUseBlock(id=p["item"]["id"], name="WebSearch",
                                                                    input={"query": p["item"].get("query") or ""})], model=self.model))
        elif method == "turn/completed":
            t = p["turn"]
            self._result(_why(t.get("error")) if t["status"] == "failed" else "")

    async def _request(self, method, p):
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            return {"decision": "decline"}      # 自带的命令和改文件不放行，只走 me 的工具
        if method != "item/tool/call":
            return None
        full, target = self.names.get(p.get("tool"), ("", None))
        args, cid = p.get("arguments"), str(p.get("callId"))
        args = args if isinstance(args, dict) else {}
        self.q.put_nowait(AssistantMessage(content=[ToolUseBlock(id=cid, name=full or str(p.get("tool")), input=args)], model=self.model))
        items, bad = await self._tool(full, target, args, cid, p.get("threadId") != self.thread)
        text = "\n".join(x["text"] if x["type"] == "inputText" else "[图片]" for x in items)
        self.q.put_nowait(UserMessage(content=[ToolResultBlock(tool_use_id=cid, content=text, is_error=bad)]))
        return {"success": not bad, "contentItems": items}

# ---------- 一次性判断（和 llm.run_claude 同样的参数、同样返回 dict） ----------
async def _once(prompt, system, schema, cwd, images, want):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC_"))}
    s, done, said = Server(profiles([], []), env, str(cwd)), asyncio.get_running_loop().create_future(), []

    def notify(method, p):
        if method == "item/completed" and p["item"]["type"] == "agentMessage":
            said.append(p["item"]["text"])
        elif method in ("turn/completed", "closed") and not done.done():
            t = p.get("turn") or {"status": "failed", "error": {"message": "Codex 断开了"}}
            done.set_result(_why(t.get("error")) if t["status"] == "failed" else "")
    s.on_notify = notify
    try:
        await s.start()
        r = await s.call("thread/start", {"cwd": str(cwd), "approvalPolicy": "never", "ephemeral": True, "model": await s.model(want),
                                          "baseInstructions": system + "\n\n只输出一个 JSON，不写别的，符合这个 schema：\n" + json.dumps(schema, ensure_ascii=False),
                                          "config": {**await s.quiet(), "web_search": "disabled"}})
        await s.call("turn/start", {"threadId": r["thread"]["id"], "effort": "low", "input": [
            *({"type": "localImage", "path": str(Path(p).resolve())} for p in images or []), {"type": "text", "text": prompt}]})
        err = await done
        if err:
            llm._raise("codex 出错：" + err)
        return said[-1] if said else ""
    finally:
        await s.stop()


def run(prompt, system, schema, cwd=None, timeout=180, images=None, model="", want="", **_):
    async def go():
        async with asyncio.timeout(timeout):
            return await _once(prompt, system, schema, cwd or tempfile.gettempdir(), images, want)
    try:
        text = asyncio.run(go())
    except TimeoutError:
        raise llm.LLMError("codex 超时")
    except CodexError as e:
        llm._raise(str(e))
    m = re.search(r"\{.*\}", text, re.S)
    try:
        out = json.loads(m.group(0)) if m else None
    except ValueError:
        out = None
    if not isinstance(out, dict):
        raise llm.LLMError("codex 没返回合法 JSON")
    return out
