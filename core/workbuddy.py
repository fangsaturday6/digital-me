"""WorkBuddy Code 的 stream-json 接口。只开放 me 转发的 MCP 工具，审批与执行均在 me 内。"""
import asyncio
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from . import codex, llm, oslib, workbuddy_setup

FILES = "me_files"
INIT = "me-init"


class WorkBuddyError(llm.LLMError):
    """只携带适合展示给用户的固定提示，不含 CLI 原始输出。"""


def _failure(msg):
    if llm.is_auth(msg) or re.search(r"please login|not logged|sign in|unauthorized|未登录|请先登录|登录失效", msg, re.IGNORECASE):
        raise llm.AuthError("WorkBuddy 需要登录（/login）")
    if re.search(r"quota|limit|credits|额度|积分|429", msg, re.IGNORECASE):
        raise WorkBuddyError("WorkBuddy 额度不足或请求过于频繁，请检查账户积分或稍后再试")
    raise WorkBuddyError("WorkBuddy 调用失败，请检查登录状态、模型和网络")


def _env(base):
    # 使用 CLI 自己的登录态，禁止继承外部模型密钥、业务凭据或自动授权标记。
    clean = {k: v for k, v in base.items() if k.upper() in workbuddy_setup.STATUS_ENV}
    return {**clean, "CODEBUDDY_DISABLE_AUTO_MEMORY": "1", "CODEBUDDY_DISABLE_PARENT_MEMORY": "1",
            "CODEBUDDY_DEFER_TOOL_LOADING": "false"}


def _command(want, servers=()):
    cmd = workbuddy_setup.command()
    if not cmd:
        raise WorkBuddyError("请先在「设置 → 模型」安装 WorkBuddy 命令行工具")
    config = {name: {"type": "sdk", "name": name} for name in servers}
    return [*cmd, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": config}), "--setting-sources", "none",
            *(["--model", want] if want else [])]


def _answer(stdout):
    for line in reversed(stdout.splitlines()):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "result":
            continue
        if obj.get("is_error"):
            _failure(str(obj.get("result")) + str(obj.get("errors")))
        data = obj.get("structured_output")
        if not isinstance(data, dict):
            try:
                data = json.loads(str(obj.get("result")))
            except ValueError:
                break
        if isinstance(data, dict):
            return data
        break
    raise WorkBuddyError("WorkBuddy 没有返回有效的 JSON")


def run(prompt, system, schema, cwd=None, timeout=180, images=None, want="", **_):
    """单轮判断始终在空目录中运行，输入走 stdin，不开放文件、命令或 MCP。"""
    cmd = [*_command(want), "--tools", "StructuredOutput", "--json-schema", json.dumps(schema, ensure_ascii=False),
           "--no-session-persistence", "--max-turns", "5"]
    data = llm._user_message(prompt, images) if images else json.dumps(
        {"type": "user", "message": {"role": "user", "content": prompt}}, ensure_ascii=False) + "\n"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "instructions.txt"
            path.write_text(system, encoding="utf-8")
            result = subprocess.run([*cmd, "--system-prompt-file", str(path)], input=data, timeout=timeout, cwd=tmp,
                                    capture_output=True, check=False, text=True, encoding="utf-8", errors="replace",
                                    env=_env(os.environ), **oslib.quiet())
    except subprocess.TimeoutExpired:
        raise WorkBuddyError("WorkBuddy 响应超时，请检查登录状态和网络") from None
    except OSError:
        raise WorkBuddyError("WorkBuddy 启动失败，请重新安装命令行工具") from None
    if result.returncode:
        _failure(result.stderr + result.stdout[-2000:])
    return _answer(result.stdout)


def _content(item):
    if item["type"] == "inputImage":
        mime, _, data = item["imageUrl"].partition(";base64,")
        return {"type": "image", "mimeType": mime.removeprefix("data:"), "data": data}
    return {"type": "text", "text": item["text"]}


class WorkBuddyClient(codex.ToolBridge):
    engine = "workbuddy"
    ephemeral = False
    model_want = ""
    proc = None
    stopped = False
    finished = False
    temp = None

    async def connect(self):
        self.env = _env({**os.environ, **(self.o.env or {})})
        self.hub = codex.Hub(self.o.mcp_servers or {}, self.env)
        try:
            found = await self.hub.start()
            self.catalog = self._catalog(found)
            self.temp = tempfile.TemporaryDirectory()
            cmd = self._args()
            self.proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.env,
                cwd=self.cwd, limit=codex.LINE_MAX, **oslib.quiet())
            async with asyncio.timeout(45):
                await self._initialize()
        except (OSError, TimeoutError):
            await self.disconnect()
            raise WorkBuddyError("WorkBuddy 启动失败或超时，请检查登录状态并更新命令行工具") from None
        except BaseException:
            await self.disconnect()
            raise

    def _catalog(self, found):
        catalog = {}
        for full, (server, tool) in found.items():
            if server == FILES:
                raise WorkBuddyError("WorkBuddy 工具服务名称冲突")
            catalog.setdefault(server, []).append({"name": tool.name, "description": str(tool.description or tool.name)[:4000],
                                                   "inputSchema": tool.input_schema})
            self.names[server, tool.name] = full, (server, tool.name)
        for name in self.o.tools or []:
            if name not in codex.BUILTIN or (name == "Bash" and not codex.exe()):
                continue
            desc, schema = codex.BUILTIN[name]
            catalog.setdefault(FILES, []).append({"name": name, "description": desc, "inputSchema": schema})
            self.names[FILES, name] = name, None
        return catalog

    def _args(self):
        roots = [Path(p["path"]) / "skills" for p in self.o.plugins or []]
        self.skills = codex.skills(roots) if "Skill" in (self.o.tools or []) else {}
        system = self._system(self.skills, strip_prefix=False)
        path = Path(self.temp.name) / "instructions.txt"
        path.write_text(system + "\n文件和技能工具在 mcp__me_files__ 下，只能调用已列出的工具。", encoding="utf-8")
        args = [*_command(self.model_want, self.catalog), "--tools", "", "--system-prompt-file", str(path)]
        if self.catalog:
            args += ["--allowedTools", *(f"mcp__{n}" for n in self.catalog)]
        # 仅办理对话需要跨轮恢复，分拣和整理记忆均使用临时会话。
        if self.ephemeral or (not self.o.resume and self.o.permission_mode != "auto"):
            return [*args, "--no-session-persistence"]
        return [*args, "--resume", self.o.resume] if self.o.resume else args

    async def _bash(self, args):
        # 只借用已有的本机命令沙箱，不启动 Codex 模型会话。沙箱不可用时不执行。
        if not self.srv:
            self.srv = codex.Server(codex.profiles([os.path.realpath(self.cwd)], self.deny), self.env, self.cwd)
            await self.srv.start()
        return await super()._bash(args)

    async def _send(self, obj):
        try:
            self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
            await self.proc.stdin.drain()
        except OSError:
            raise WorkBuddyError("WorkBuddy 已断开") from None

    async def _read(self):
        while line := await self.proc.stdout.readline():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                return obj
        raise WorkBuddyError("WorkBuddy 意外退出，请检查登录或更新命令行工具")

    async def _initialize(self):
        await self._send({"type": "control_request", "request_id": INIT, "request": {
            "subtype": "initialize", "sdkMcpServers": list(self.catalog), "hasPrompt": True}})
        while True:
            obj = await self._read()
            if obj.get("type") == "control_request":
                await self._control(obj, ready=False)
            if obj.get("type") == "control_response" and obj["response"].get("request_id") == INIT:
                if obj["response"].get("subtype") != "success":
                    _failure(str(obj["response"].get("error")))
                self.model = (obj["response"].get("response") or {}).get("currentModelId") or self.model_want or "WorkBuddy"
                return

    async def _control(self, obj, ready=True):
        req = obj["request"]
        reply = {"request_id": obj["request_id"]}
        if req.get("subtype") == "mcp_message":
            result = await self._rpc(req.get("server_name"), req["message"], obj["request_id"], ready)
            reply = {**reply, "subtype": "success", "response": {"mcp_response": result}}
        else:
            reply = {**reply, "subtype": "error", "error": "仅允许工作台提供的工具"}
        if not self.stopped:
            await self._send({"type": "control_response", "response": reply})

    async def _rpc(self, server, msg, cid, ready):
        method = msg.get("method")
        if "id" not in msg:
            return {"jsonrpc": "2.0", "result": {}}
        base = {"jsonrpc": "2.0", "id": msg["id"]}
        if method == "initialize":
            result = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": server, "version": "1.0"}}
        elif method == "tools/list":
            result = {"tools": self.catalog.get(server, [])}
        elif method == "tools/call" and ready and not self.stopped:
            result = await self._call(server, msg["params"], cid)
        else:
            return {**base, "error": {"code": -32601, "message": "不支持此操作"}}
        return {**base, "result": result}

    async def _call(self, server, params, cid):
        name, args = params.get("name"), params.get("arguments", {})
        target = self.names.get((server, name)) if isinstance(name, str) else None
        if not target or not isinstance(args, dict):
            return {"isError": True, "content": [{"type": "text", "text": "工具或参数无效"}]}
        full, dest = target
        items, bad = await self._tool(full, dest, args, cid, False)
        content = [_content(x) for x in items]
        self.q.put_nowait(UserMessage(content=[ToolResultBlock(tool_use_id=cid, content=content, is_error=bad)]))
        return {"content": content, "isError": bad}

    def _tool_event(self, msg):
        req = msg["request"]
        rpc = req.get("message") or {}
        if req.get("subtype") != "mcp_message" or rpc.get("method") != "tools/call" or "id" not in rpc:
            return None
        params = rpc.get("params") or {}
        name, args = params.get("name"), params.get("arguments", {})
        target = self.names.get((req.get("server_name"), name)) if isinstance(name, str) else None
        if target and isinstance(args, dict):
            block = ToolUseBlock(id=msg["request_id"], name=target[0], input=args)
            return AssistantMessage(content=[block], model=self.model)
        return None

    async def query(self, prompt):
        await self._send({"type": "user", "message": {"role": "user", "content": prompt}})

    async def receive_response(self):
        if self.finished:
            return
        while not self.stopped:
            try:
                msg = await self._read()
            except WorkBuddyError:
                if self.stopped:
                    return
                raise
            kind = msg.get("type")
            if kind == "control_request":
                if event := self._tool_event(msg):
                    yield event
                await self._control(msg)
                while not self.q.empty():
                    yield self.q.get_nowait()
            elif kind == "system" and msg.get("subtype") == "init":
                self.model = msg.get("model") or self.model
                self.thread = "" if self.ephemeral else msg.get("session_id", "")
                yield SystemMessage(subtype="init", data={"session_id": self.thread, "model": self.model,
                    "tools": [v[0] for v in self.names.values()],
                    "mcp_servers": [{"name": k, "status": v} for k, v in self.hub.status.items()]})
            elif kind == "assistant" and not msg.get("parent_tool_use_id"):
                blocks = [TextBlock(text=b["text"]) for b in msg["message"]["content"] if b.get("type") == "text"]
                if blocks:
                    yield AssistantMessage(content=blocks, model=self.model)
            elif kind == "result":
                self.finished = True
                if msg.get("is_error"):
                    _failure(str(msg.get("result")) + str(msg.get("errors")))
                yield ResultMessage(subtype="success", is_error=False, result=msg.get("result"), duration_ms=0,
                                    duration_api_ms=0, num_turns=msg.get("num_turns", 1), session_id=self.thread)
                return

    async def interrupt(self):
        self.stopped = True
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.terminate()
                await asyncio.wait_for(self.proc.wait(), 3)
            except TimeoutError:
                self.proc.kill()
                await asyncio.wait_for(self.proc.wait(), 3)
            except ProcessLookupError:
                return

    async def disconnect(self):
        try:
            await self.interrupt()
        finally:
            if self.srv:
                await self.srv.stop()
            if self.hub:
                await self.hub.stop()
            if self.temp:
                self.temp.cleanup()
