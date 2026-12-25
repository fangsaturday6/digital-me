import json
import shlex

import pytest

from core import codex, config, engine, llm, settings


def _run(out="", code=0):
    return lambda *a, **k: type("R", (), {"returncode": code, "stdout": out, "stderr": ""})()


def test_pause_until_successful_explicit_test(cfg, monkeypatch):
    calls = []
    def reject(*a, **kw):
        calls.append(1)
        raise llm.AuthError("OAuth token revoked")
    monkeypatch.setattr(llm, "run_claude", reject)
    for _ in range(4):
        with pytest.raises(llm.AuthError):
            engine.ask(cfg)("x", "", {})
    assert len(calls) == 1
    assert not engine.test(cfg)["ok"] and len(calls) == 2
    monkeypatch.setattr(llm, "run_claude", lambda *a, **kw: {"n": 3})
    assert not engine.test(cfg)["ok"] and engine.paused(cfg)
    settings.update(cfg, engine="api")
    monkeypatch.setattr(llm, "run_claude", lambda *a, **kw: {"n": 2})
    assert engine.test(cfg)["ok"] and not engine.paused(cfg)
    settings.update(cfg, engine="claude")
    assert engine.paused(cfg)
    assert engine.test(cfg)["ok"] and not engine.paused(cfg)
    assert engine.ask(cfg)("x", "", {}) == {"n": 2}


def test_default_and_unknown_fall_back(cfg):
    assert engine.name(cfg) == "claude" and engine.key_env(cfg) == {}
    settings.update(cfg, engine="别的")
    assert engine.name(cfg) == "claude"


def test_save_key_never_shown(cfg, monkeypatch):
    from core import workbuddy_setup
    monkeypatch.setattr(workbuddy_setup, "status", lambda run: "missing")
    monkeypatch.setattr(engine, "_exe", lambda w: "/x/" + w)
    assert engine.save(cfg, {"engine": "api"})["field"] == "key" and engine.name(cfg) == "claude"
    assert engine.save(cfg, {"engine": "api", "key": "k" * 20, "base_url": "ftp://x"})["field"] == "base_url"
    assert engine.save(cfg, {"engine": "api", "key": "k" * 20, "base_url": "https://gw.test"})["ok"]
    assert engine.key_env(cfg) == {engine.KEY: "k" * 20, engine.URL: "https://gw.test"}
    d = engine.to_json(cfg, _run('{"loggedIn": true}'))
    assert "kkkk" not in json.dumps(d) and d["engine"] == "api" and d["states"] == {"claude": "ok", "codex": "ok", "api": "ok", "workbuddy": "missing"}
    assert engine.save(cfg, {"engine": "codex"})["ok"] and engine.key_env(cfg) == {}      # 换走以后密钥不再带给子进程
    assert config.creds(cfg)[engine.KEY] == "k" * 20 and not engine.save(cfg, {"engine": "gpt"})["ok"]


def test_key_beats_login_token(cfg, monkeypatch):
    monkeypatch.setenv(llm.TOKEN_ENV, "tok")
    engine.save(cfg, {"engine": "api", "key": "k" * 20})
    env = llm.child_env(cfg)
    assert env[engine.KEY] == "k" * 20 and llm.TOKEN_ENV not in env


def test_client_follows_choice(cfg):
    assert not issubclass(engine.client(cfg), codex.CodexClient)
    settings.update(cfg, engine="codex")
    assert issubclass(engine.client(cfg), codex.CodexClient) and "codex login" in engine.auth_hint(cfg)


def test_try_moves_setup_on(cfg, monkeypatch):
    settings.update(cfg, setup="engine")
    monkeypatch.setattr(engine, "ask", lambda c: lambda *a, **k: {"n": 3})
    assert not engine.test(cfg)["ok"] and settings.load(cfg)["setup"] == "engine"
    monkeypatch.setattr(engine, "ask", lambda c: lambda *a, **k: {"n": 2})
    assert engine.test(cfg)["ok"] and settings.load(cfg)["setup"] == "was"

    def out(*a, **k):
        raise llm.AuthError("http://x 401")
    monkeypatch.setattr(engine, "ask", lambda c: out)
    assert "http" not in engine.test(cfg)["error"]


def test_setup_opens_terminal_only_for_known(cfg, monkeypatch):
    ran = []
    monkeypatch.setattr(engine, "_exe", lambda w: "/x/codex" if w == "codex" else None)
    assert not engine.setup(cfg, {"engine": "rm -rf"}, ran.append)["ok"]
    assert engine.setup(cfg, {"engine": "codex"}, lambda c, **k: ran.append(c))["ok"]
    with open(ran[0][-1], encoding="utf-8") as f:
        assert shlex.split(f.read().splitlines()[1]) == ["/x/codex", "login"]


def test_codex_sandbox_denies_keys(tmp_path):
    text = json.dumps(codex.profiles([str(tmp_path)], ["/secret"]), ensure_ascii=False)
    assert "/secret" in text and "deny" in text


def test_only_manual_test_rereads_rotated_file(cfg, monkeypatch):
    monkeypatch.setattr(llm, "_held", {})
    llm.TOKEN_FILE.write_text("old")
    llm.load_token()
    engine.pause(cfg)
    llm.TOKEN_FILE.write_text("fresh")
    monkeypatch.setattr(llm, "run_claude", lambda *a, **kw: {"n": 2 if llm.token() == "fresh" else 3})
    assert engine.to_json(cfg, _run())["claude_paused"] and llm.token() == "old"
    assert engine.test(cfg)["ok"] and not engine.paused(cfg)


def test_explicit_environment_token_keeps_priority(cfg, monkeypatch):
    monkeypatch.setattr(llm, "_held", {})
    monkeypatch.setenv(llm.TOKEN_ENV, "explicit")
    llm.TOKEN_FILE.write_text("file")
    llm.load_token()
    engine.pause(cfg)
    monkeypatch.setattr(llm, "run_claude", lambda *a, **kw: {"n": 2 if llm.token() == "explicit" else 3})
    assert engine.test(cfg)["ok"]


def test_late_auth_error_only_blocks_original_engine(cfg, monkeypatch):
    def fail(*args, **kw):
        settings.update(cfg, engine="codex")
        raise llm.AuthError("401")
    monkeypatch.setattr(llm, "run_claude", fail)
    with pytest.raises(llm.AuthError):
        engine.ask(cfg)("q", "", {})
    assert not engine.paused(cfg)
    settings.update(cfg, engine="claude")
    assert engine.paused(cfg)


def test_codex_mode_never_checks_claude_after_login(cfg, monkeypatch):
    from core import workbuddy_setup
    monkeypatch.setattr(workbuddy_setup, "status", lambda run: "missing")
    settings.update(cfg, engine="codex")
    monkeypatch.setattr(engine, "_exe", lambda w: "/x/" + w)
    monkeypatch.setattr(llm, "_held", {llm.TOKEN_ENV: "test-relogin"})
    monkeypatch.setattr(llm, "exe", lambda: "/x/claude")
    assert llm.TOKEN_ENV not in llm.child_env(cfg)
    monkeypatch.setattr(llm, "_held", {})
    def only_codex(cmd, **kw):
        assert cmd[0] == "/x/codex"
        return _run()()
    assert engine.to_json(cfg, only_codex)["claude_paused"]
    assert issubclass(engine.client(cfg), codex.CodexClient)
    monkeypatch.setattr(llm, "run_claude", lambda *a, **kw: pytest.fail("Claude fallback"))
    monkeypatch.setattr(codex, "run", lambda *a, **kw: (_ for _ in ()).throw(llm.LLMError("offline")))
    with pytest.raises(llm.LLMError, match="offline"):
        engine.ask(cfg)("q", "", {})


def test_codex_startup_does_not_read_claude_file(cfg, monkeypatch):
    monkeypatch.setattr(llm, "_held", {})
    llm.TOKEN_FILE.write_text("rotated")
    settings.update(cfg, engine="codex")
    engine.prepare(cfg)
    assert not llm.token()
    assert engine.save(cfg, {"engine": "claude"})["ok"]
    monkeypatch.setattr(llm, "run_claude", lambda *a, **kw: {"n": 2 if llm.token() == "rotated" else 0})
    assert engine.test(cfg)["ok"]


def test_guest_codex_threads_use_ephemeral_mode(cfg):
    from dataclasses import replace
    settings.update(cfg, engine="codex")
    assert engine.client(replace(cfg, guest=True)).ephemeral
    assert not engine.client(cfg).ephemeral


def test_no_claude_credentials_in_guest_codex_session(cfg, monkeypatch, tmp_path):
    import asyncio
    from dataclasses import replace
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock

    settings.update(cfg, engine="codex")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "session-test")
    monkeypatch.setenv(llm.TOKEN_ENV, "session-test")
    server = NS(start=AsyncMock(), stop=AsyncMock(), quiet=AsyncMock(return_value={}),
                model=AsyncMock(return_value="codex"), call=AsyncMock(return_value={"thread": {"id": "test"}}))
    def start(args, env, cwd):
        assert not any(k.startswith(("CLAUDE", "ANTHROPIC_")) for k in env)
        return server
    monkeypatch.setattr(codex, "Server", start)
    options = NS(cwd=tmp_path, settings="{}", hooks={"PreToolUse": [NS(hooks=[None])]},
                 env={}, mcp_servers={}, plugins=[], tools=[], system_prompt="test", resume=None)
    async def check():
        client = engine.client(replace(cfg, guest=True))(options)
        await client.connect()
        await client.disconnect()
    asyncio.run(check())
    method, payload = server.call.await_args.args
    assert method == "thread/start" and payload["ephemeral"] is True
