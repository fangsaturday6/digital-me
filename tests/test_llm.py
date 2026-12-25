import json
import os
from types import SimpleNamespace

import pytest

from core import llm


def runner(stdout, code=0, stderr=""):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        seen["cwd"] = kw["cwd"]
        seen["input"] = kw.get("input")
        return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)

    run.seen = seen
    return run


def test_structured_output(tmp_path):
    r = runner(json.dumps({"structured_output": {"a": 1}}))
    assert llm.run_claude("p", "s", {"type": "object"}, tmp_path, runner=r) == {"a": 1}
    cmd = r.seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == ""          # 不给任何工具
    assert "--no-session-persistence" in cmd
    assert r.seen["cwd"] == str(tmp_path)


def test_fallback_to_json_in_text(tmp_path):
    r = runner(json.dumps({"result": "好的 {\"b\": 2} 结束"}))
    assert llm.run_claude("p", "s", {}, tmp_path, runner=r) == {"b": 2}


def test_auth_error(tmp_path):
    r = runner(json.dumps({"is_error": True, "result": "Please run /login to authenticate"}), code=1)
    with pytest.raises(llm.AuthError):
        llm.run_claude("p", "s", {}, tmp_path, runner=r)


def test_garbage(tmp_path):
    with pytest.raises(llm.LLMError):
        llm.run_claude("p", "s", {}, tmp_path, runner=runner("not json", code=2, stderr="boom"))


def test_bad_json_in_text(tmp_path):
    r = runner(json.dumps({"result": "{a} 和 {b}"}))
    with pytest.raises(llm.LLMError):
        llm.run_claude("p", "s", {}, tmp_path, runner=r)


def test_timeout_and_missing_cli(tmp_path):
    import subprocess

    def boom(exc):
        def run(cmd, **kw):
            raise exc
        return run

    with pytest.raises(llm.LLMError, match="超时"):
        llm.run_claude("p", "s", {}, tmp_path, runner=boom(subprocess.TimeoutExpired("claude", 1)))
    with pytest.raises(llm.LLMError, match="找不到"):
        llm.run_claude("p", "s", {}, tmp_path, runner=boom(FileNotFoundError()))


def test_is_error_with_zero_exit(tmp_path):
    r = runner(json.dumps({"is_error": True, "result": "something broke"}), code=0)
    with pytest.raises(llm.LLMError) as e:
        llm.run_claude("p", "s", {}, tmp_path, runner=r)
    assert not isinstance(e.value, llm.AuthError)


def test_login_hint_is_auth_error(tmp_path):
    r = runner(json.dumps({"is_error": True, "result": "Please run /login"}), code=1)
    with pytest.raises(llm.AuthError):
        llm.run_claude("p", "s", {}, tmp_path, runner=r)


def test_401_matches_whole_word_only(tmp_path):
    r = runner("not json", code=1, stderr="upstream failed, request id req-40123")
    with pytest.raises(llm.LLMError) as e:
        llm.run_claude("p", "s", {}, tmp_path, runner=r)
    assert not isinstance(e.value, llm.AuthError)
    r = runner("not json", code=1, stderr="API Error: 401 Unauthorized")
    with pytest.raises(llm.AuthError):
        llm.run_claude("p", "s", {}, tmp_path, runner=r)


def make_imgs(tmp_path):
    a, b = tmp_path / "a.png", tmp_path / "b.jpg"
    a.write_bytes(b"\x89PNG\r\n\x1a\n1")
    b.write_bytes(b"\xff\xd8\xff2")
    return [a, b]


def test_images_go_through_stdin_with_no_tools(tmp_path):
    r = runner(json.dumps({"structured_output": {"a": 1}}))
    out = llm.run_claude("看图", "s", {}, tmp_path, runner=r, images=make_imgs(tmp_path))
    assert out == {"a": 1}
    cmd = r.seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "Read" not in cmd and "--allowedTools" not in cmd and "--add-dir" not in cmd
    assert cmd[cmd.index("--input-format") + 1] == "stream-json" and cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd
    assert "看图" not in cmd                                  # prompt 不在 argv 里
    assert r.seen["cwd"] == str(tmp_path)
    line = r.seen["input"]
    assert line.endswith("\n") and "\n" not in line[:-1]
    msg = json.loads(line)
    assert msg["type"] == "user" and msg["message"]["role"] == "user"
    blocks = msg["message"]["content"]
    assert [b["type"] for b in blocks] == ["image", "image", "text"] and blocks[-1]["text"] == "看图"
    assert blocks[0]["source"]["media_type"] == "image/png" and blocks[1]["source"]["media_type"] == "image/jpeg"
    import base64
    assert base64.b64decode(blocks[0]["source"]["data"]) == b"\x89PNG\r\n\x1a\n1"
    assert blocks[0]["source"]["type"] == "base64"


def test_images_result_in_multiline_stream(tmp_path):
    stream = "\n".join(json.dumps(x) for x in [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {}},
        {"type": "result", "is_error": False, "structured_output": {"ok": 1}}])
    r = runner(stream)
    assert llm.run_claude("p", "s", {}, tmp_path, runner=r, images=make_imgs(tmp_path)) == {"ok": 1}
    r = runner(json.dumps([{"type": "system"}, {"type": "result", "structured_output": {"ok": 2}}]))
    assert llm.run_claude("p", "s", {}, tmp_path, runner=r, images=make_imgs(tmp_path)) == {"ok": 2}


def test_images_stream_error_result(tmp_path):
    stream = json.dumps({"type": "result", "is_error": True, "result": "Please run /login"})
    with pytest.raises(llm.AuthError):
        llm.run_claude("p", "s", {}, tmp_path, runner=runner(stream, code=1), images=make_imgs(tmp_path))


def test_no_images_keeps_argv_prompt(tmp_path):
    r = runner(json.dumps({"structured_output": {}}))
    llm.run_claude("p", "s", {}, tmp_path, runner=r)
    cmd = r.seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == "" and "--input-format" not in cmd and "--allowedTools" not in cmd
    assert r.seen["input"] is None
    assert r.seen["cwd"] == str(tmp_path)


def test_load_token_from_file(tmp_path):
    f = tmp_path / "tok"
    f.write_text("  sk-abc\n")
    env = {}
    assert llm.load_token(f, env) is True
    assert env[llm.TOKEN_ENV] == "sk-abc"
    assert "setup-token" in llm.auth_hint(env)


def test_load_token_keeps_existing_and_skips_missing(tmp_path):
    env = {llm.TOKEN_ENV: "old"}
    f = tmp_path / "tok"
    f.write_text("new")
    assert llm.load_token(f, env) is True and env[llm.TOKEN_ENV] == "old"
    env = {}
    assert llm.load_token(tmp_path / "none", env) is False and env == {}
    (tmp_path / "empty").write_text("\n")
    assert llm.load_token(tmp_path / "empty", env) is False and env == {}
    assert "重新登录" in llm.auth_hint(env)


def test_token_kept_out_of_process_env(tmp_path, monkeypatch):
    """长期令牌不进本进程环境（SDK 会把本进程环境并给子进程，平时的 Chrome 要短期登录）；起子进程时显式带上。"""
    monkeypatch.setattr(llm, "_held", {})
    monkeypatch.setenv(llm.TOKEN_ENV, "from-env")
    assert llm.load_token(tmp_path / "none") is True
    assert llm.TOKEN_ENV not in os.environ and llm.token() == "from-env"
    from core import config
    assert llm.child_env(config.load("example"))[llm.TOKEN_ENV] == "from-env"
    seen = {}
    def runner(cmd, **kw):
        seen.update(kw)
        raise OSError
    with pytest.raises(llm.LLMError):
        llm.run_claude("p", "s", {}, tmp_path, runner=runner)
    assert seen["env"][llm.TOKEN_ENV] == "from-env"


@pytest.mark.parametrize("fields", [{"error": "authentication_failed"}, {"is_error": True, "api_error_status": 401},
                                    {"is_error": True, "errors": ["OAuth token revoked"]}])
def test_structured_login_failures(fields, tmp_path):
    with pytest.raises(llm.AuthError):
        llm.check_auth(SimpleNamespace(**fields))
    with pytest.raises(llm.AuthError):
        llm.run_claude("q", "", {}, tmp_path, runner=runner(json.dumps(fields), code=1))


def test_not_login_failures():
    for fields in ({"result": "401 OAuth", "is_error": False}, {"is_error": True, "api_error_status": 429},
                   {"is_error": True, "result": "OAuth proxy timeout"}):
        llm.check_auth(SimpleNamespace(**fields))
