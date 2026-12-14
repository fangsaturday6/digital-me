"""调本机 claude CLI 做结构化判断。分拣时不给任何工具（图片直接放进消息）、不加载 MCP 和 settings、不保存会话。"""
import base64
import json
import os
import re
import subprocess
from pathlib import Path


TOKEN_FILE = Path.home() / ".config" / "me" / "claude-oauth-token"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"


_held = {}   # 长期令牌只放在这里，不进本进程的环境：SDK 起子进程会把本进程环境整个并进去，用短期登录（平时的 Chrome 要它）时就去不掉了


def token():
    return _held.get(TOKEN_ENV, "")


def load_token(path=None, env=None):
    """读 claude setup-token 生成的长期令牌，之后起 claude 子进程时显式带上（llm.child_env、run_claude），不靠钥匙串里会过期的短期登录。
    已经有就不动；本进程环境里带进来的也挪到这里。文件不存在或是空的就什么也不做。返回是否在用长期令牌。"""
    if env is None:
        env = _held
        if os.environ.get(TOKEN_ENV):
            env[TOKEN_ENV] = os.environ.pop(TOKEN_ENV)
    if env.get(TOKEN_ENV):
        return True
    try:
        tok = Path(path or TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if tok:
        env[TOKEN_ENV] = tok
    return bool(tok)


def auth_hint(env=None):
    """登录失效时给人看的下一步。"""
    env = {**os.environ, **_held} if env is None else env
    if env.get(TOKEN_ENV):
        return "Claude 长期令牌失效，在终端里运行 claude setup-token 重新生成"
    return "Claude 登录过期，在终端里运行 claude 重新登录"


class LLMError(RuntimeError):
    pass


class AuthError(LLMError):
    """Claude 登录过期，这一轮后面的会话不用再试了。"""


def _raise(msg):
    low = msg.lower()
    if any(k in low for k in ("authenticate", "oauth", "/login")) or re.search(r"\b401\b", low):
        raise AuthError(msg)
    raise LLMError(msg)


def _parse_output(stdout):
    """--output-format json 是单个对象；带图片走 stream-json 输入时可能是数组或多行，取最后一个 type=result。"""
    try:
        out = json.loads(stdout)
    except ValueError:
        objs = []
        for line in (stdout or "").splitlines():
            if line.strip():
                objs.append(json.loads(line))   # 任何一行坏了都按解析失败处理
        if not objs:
            raise ValueError("empty")
        out = objs
    if isinstance(out, list):
        res = [o for o in out if isinstance(o, dict) and o.get("type") == "result"]
        if not res:
            raise ValueError("no result")
        out = res[-1]
    return out


MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}


def _user_message(prompt, images):
    blocks = [{"type": "image", "source": {"type": "base64", "media_type": MEDIA_TYPES[Path(p).suffix.lower()],
                                           "data": base64.b64encode(Path(p).read_bytes()).decode()}}
              for p in images]
    blocks.append({"type": "text", "text": prompt})
    return json.dumps({"type": "user", "message": {"role": "user", "content": blocks}}, ensure_ascii=False) + "\n"


def run_claude(prompt, system, schema, cwd, model="sonnet", timeout=180, runner=subprocess.run, images=None):
    """images：图片路径列表。有图时 prompt 和图片一起从 stdin 以 stream-json 传入；任何情况下都不给工具。"""
    head = ["claude", "-p"] + ([] if images else [prompt]) + (["--input-format", "stream-json"] if images else [])
    cmd = head + ["--model", model, "--tools", "", "--strict-mcp-config",
                  "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "", "--no-session-persistence",
                  "--output-format", "stream-json" if images else "json"] + (["--verbose"] if images else []) + [
                  "--json-schema", json.dumps(schema), "--system-prompt", system]
    extra = {"input": _user_message(prompt, images)} if images else {}
    if token():
        extra["env"] = {**os.environ, TOKEN_ENV: token()}
    try:
        r = runner(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout, cwd=str(cwd), **extra)
    except subprocess.TimeoutExpired:
        raise LLMError("claude 超时")
    except OSError:
        raise LLMError("找不到 claude 命令")
    try:
        out = _parse_output(r.stdout)
    except ValueError:
        _raise(f"claude 退出码 {r.returncode}: {r.stderr[-300:]}")
    if r.returncode != 0 or (isinstance(out, dict) and out.get("is_error")):
        _raise("claude 出错：" + str(out.get("result") if isinstance(out, dict) else r.stderr[-300:]))
    if isinstance(out, dict) and isinstance(out.get("structured_output"), dict):
        return out["structured_output"]
    text = out.get("result", "") if isinstance(out, dict) else str(out)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise LLMError("claude 没返回 JSON")
    try:
        return json.loads(m.group(0))
    except ValueError:
        raise LLMError("claude 没返回合法 JSON")


DROP_PREFIX = ("CLAUDE", "ANTHROPIC_", "MCP_")
DROP_NAMES = {"PYTHONIOENCODING", "PYTHONSTARTUP", "PYTHONHOME", "BUN_OPTIONS", "NODE_OPTIONS", "IS_SANDBOX"}


def child_env(cfg):
    """起 claude 子进程（Agent SDK）用的环境：去掉本进程里 Claude 自己的变量，带上长期令牌、本项目和 [work] 里配的 PATH。"""
    from . import config as config_mod
    w = cfg.extra.get("work", {})
    keep = set(w.get("env_keep", []))
    env = {k: v for k, v in os.environ.items()
           if k in keep or not (k.startswith(DROP_PREFIX) or k in DROP_NAMES)}
    tok = os.environ.get(TOKEN_ENV) or token()
    if tok:   # 长期令牌：claude 自己登录用
        env[TOKEN_ENV] = tok
    env["PYTHONPATH"] = str(config_mod.ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    extra = [str(Path(p).expanduser()) for p in w.get("extra_path", [])]
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env
