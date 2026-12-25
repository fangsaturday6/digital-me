"""通过真实 stdio 子进程模拟 WorkBuddy 协议，不访问登录凭证和网络。"""
import asyncio
import json
import sys

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    HookMatcher,
    ResultMessage,
    SystemMessage,
    create_sdk_mcp_server,
    tool,
)

from core import llm, workbuddy_setup


@pytest.fixture
def cli(tmp_path, monkeypatch):
    script = tmp_path / "fake.py"
    monkeypatch.setattr(workbuddy_setup, "command", lambda: [sys.executable, str(script)])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-pass")
    monkeypatch.setenv("CODEBUDDY_API_KEY", "should-not-pass")
    script.write_text('''
import json, sys, os, time
a = sys.argv
assert not any(k in os.environ for k in ("ANTHROPIC_API_KEY", "CODEBUDDY_API_KEY", "CLAUDE_CONFIG_DIR"))
assert "--strict-mcp-config" in a and "--setting-sources" in a and "--dangerously-skip-permissions" not in a
def send(**v):
    print(json.dumps(v), flush=True)
def read():
    return json.loads(input())
def mcp(method, **params):
    msg = {"method":method, "params":params, "id":1, "jsonrpc":"2.0"}
    send(type="control_request",request_id="r",request={"subtype":"mcp_message","server_name":"me","message":msg})
    return read()["response"]["response"]["mcp_response"]["result"]
msg = read()
if "--json-schema" in a:
    assert "--no-session-persistence" in a
    assert a[a.index("--tools")+1] == "StructuredOutput"
    value = msg["message"]["content"]
    if isinstance(value, list):
        assert value[0]["type"]=="image"
        value = value[-1]["text"]
    if value == "auth":
        send(type="result", is_error=True, result="401 secret")
    elif value == "quota":
        send(type="result", is_error=True, result="rate limit secret")
    elif value == "bad":
        send(type="result", result="not json")
    elif value == "timeout":
        time.sleep(5)
    elif value == "text":
        send(type="result", result='{"n": 2}')
    else:
        send(type="result", structured_output={"n":2})
    sys.exit()
assert msg["request"]["subtype"] == "initialize" and a[a.index("--tools")+1] == ""
assert a[a.index("--model")+1]=="my-model"
assert "--resume" in a and "session-1" in a
assert "me" in msg["request"]["sdkMcpServers"]
assert mcp("initialize", protocolVersion="2025-11-25")["capabilities"]["tools"] == {}
assert mcp("tools/list")["tools"][0]["name"]=="ping"
send(type="control_response", response={"subtype":"success","request_id":msg["request_id"],"response":{}})
prompt = read()["message"]["content"]
send(type="system",subtype="init",session_id="session-1",model="my-model")
if prompt == "cut":
    time.sleep(20)
if prompt == "exit":
    sys.exit()
result = mcp("tools/call",name="ping",arguments={"value":"abc"})
assert result["isError"] == (prompt=="deny")
send(type="assistant", message={"content":[{"type":"text","text":"done"}]})
send(type="result",session_id="session-1",result="done",subtype="success",is_error=False)
''')
    return tmp_path


def test_judgment_images_errors_and_timeout(cli):
    from core import workbuddy as wb
    img = cli / "test.png"
    img.write_bytes(b"png")
    for prompt, images in [("ok", [img]), ("text", None)]:
        assert wb.run(prompt, "test", {}, cwd=cli, images=images, want="foo") == {"n": 2}
    for prompt, expected in [("bad", "JSON"), ("auth", "登录"), ("quota", "额度"), ("timeout", "超时")]:
        with pytest.raises(llm.AuthError if prompt == "auth" else llm.LLMError, match=expected) as error:
            wb.run(prompt, "test", {}, cwd=cli, timeout=0.2 if prompt == "timeout" else 5)
        assert "secret" not in str(error.value)


def test_missing_cli(monkeypatch):
    from core import workbuddy as wb
    monkeypatch.setattr(workbuddy_setup, "command", list)
    with pytest.raises(llm.LLMError, match="安装"):
        wb.run("ok", "", {})


def options(cwd, events, how="allow"):
    @tool("ping", "ping", {"value": str})
    async def ping(args):
        events.append(("ping", args))
        return {"content": [{"type": "text", "text": "pong"}]}

    async def gate(inp, cid, ctx):
        events.append((inp["tool_name"], inp["tool_input"]))
        return {"hookSpecificOutput": {"permissionDecision": how}}

    return ClaudeAgentOptions(cwd=cwd, tools=["Read"], settings="{}", system_prompt="test",
                              mcp_servers={"me": create_sdk_mcp_server(name="me", tools=[ping])},
                              hooks={"PreToolUse": [HookMatcher(hooks=[gate])]}, resume="session-1")


@pytest.mark.parametrize("how", ["allow", "deny", "cut", "exit"])
def test_workbuddy_session_and_gate(cli, how):
    from core.workbuddy import WorkBuddyClient

    async def check():
        events = []
        client = WorkBuddyClient(options(cli, events, how))
        client.model_want = "my-model"
        await client.connect()
        try:
            await client.query(how)
            if how == "cut":
                await client.interrupt()
                return
            if how == "exit":
                with pytest.raises(llm.LLMError):
                    async for _ in client.receive_response():
                        pass
                return
            messages = [msg async for msg in client.receive_response()]
            assert any(isinstance(m, SystemMessage) and m.data["model"] == "my-model" for m in messages)
            assert any(isinstance(m, AssistantMessage) and getattr(m.content[0], "text", "") == "done" for m in messages)
            assert isinstance(messages[-1], ResultMessage) and messages[-1].session_id == "session-1"
            assert [n for n, _ in events] == (["mcp__me__ping", "ping"] if how == "allow" else ["mcp__me__ping"])
        finally:
            await client.disconnect()
    asyncio.run(asyncio.wait_for(check(), 8))


def test_denied_and_mismatched_file_paths(tmp_path, monkeypatch):
    from core import codex, perms, workbuddy

    home = tmp_path / "test-home"
    monkeypatch.setenv("HOME", str(home))
    secret = home / ".codebuddy"
    secret.mkdir(parents=True)
    (secret / "protected").write_text("fake-secret")
    root = tmp_path / "work"
    root.mkdir()
    (root / "link").symlink_to(secret / "protected")
    opts = options(root, [])
    opts.settings = json.dumps({"permissions": {"deny": perms.default_deny()}})
    c = workbuddy.WorkBuddyClient(opts)

    async def check(name, args):
        _, bad = await c._tool(name, None, args, "id", False)
        assert bad

    asyncio.run(check("Read", {"file_path": "~/.codebuddy/protected"}))
    asyncio.run(check("Grep", {"file_path": str(root), "path": str(home), "pattern": "hi"}))
    assert "secret" not in codex._grep(root, {"pattern": "secret"})
    assert str(home / ".workbuddy") in c.deny


def test_stopped_before_gate_returns(cli):
    from core.workbuddy import WorkBuddyClient

    async def check():
        events = []
        client = WorkBuddyClient(options(cli, events))
        client.model_want = "my-model"

        async def cut(inp, cid, ctx):
            await client.interrupt()
            return {"hookSpecificOutput": {"permissionDecision": "allow"}}

        client.hook = cut
        await client.connect()
        try:
            await client.query("allow")
            stream = client.receive_response()
            assert isinstance(await anext(stream), SystemMessage)
            assert isinstance(await anext(stream), AssistantMessage)
            assert not client.stopped
            outcome = await anext(stream)
            assert outcome.content[0].is_error and not events
        finally:
            await client.disconnect()
    asyncio.run(asyncio.wait_for(check(), 6))


def test_workbuddy_env():
    from core import workbuddy
    env = workbuddy._env({"PATH": "/usr/bin", "WAS_API_KEY": "private", "BFF_KEY": "private"})
    assert "private" not in env.values()
    assert env["CODEBUDDY_DEFER_TOOL_LOADING"] == "false"
