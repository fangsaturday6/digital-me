"""调本机 claude CLI 做结构化判断。分拣时不给任何工具（图片直接放进消息）、不加载 MCP 和 settings、不保存会话。"""
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import oslib


TOKEN_FILE = Path.home() / ".config" / "me" / "claude-oauth-token"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"


def exe():
    """claude 命令：先用本机装的，没有就用 SDK 自带的那个。"""
    got = shutil.which("claude")
    if got and (not oslib.WIN or got.lower().endswith(".exe")):      # npm 装的 claude.cmd 不用：批处理会改坏参数
        return got
    import claude_agent_sdk
    p = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
    return str(p) if p.is_file() else None


_held = {}   # 长期令牌只放在这里，不进本进程的环境：SDK 起子进程会把本进程环境整个并进去，用短期登录（平时的 Chrome 要它）时就去不掉了


def token():
    return _held.get(TOKEN_ENV, "")


def isolate_token():
    if os.environ.get(TOKEN_ENV):
        _held[TOKEN_ENV] = os.environ.pop(TOKEN_ENV)
        _held["_explicit"] = True


def load_token(path=None, env=None):
    """读 claude setup-token 生成的长期令牌，之后起 claude 子进程时显式带上（llm.child_env、run_claude），不靠钥匙串里会过期的短期登录。
    已经有就不动；本进程环境里带进来的也挪到这里。文件不存在或是空的就什么也不做。返回是否在用长期令牌。"""
    if env is None:
        env = _held
        isolate_token()
    if env.get(TOKEN_ENV):
        return True
    try:
        tok = Path(path or TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if tok:
        env[TOKEN_ENV] = tok
    return bool(tok)


def reload_file_token():
    """用户主动验证时读取更新后的文件，启动时显式指定的环境令牌优先。"""
    if not _held.get("_explicit"):
        fresh = {}
        if load_token(env=fresh):
            _held[TOKEN_ENV] = fresh[TOKEN_ENV]
        elif not TOKEN_FILE.exists():
            _held.pop(TOKEN_ENV, None)
        else:
            raise AuthError("Claude 令牌文件无法读取")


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


class LoginPaused(AuthError):
    """本地拦下，尚未发出请求。"""


def check_auth(message):
    """只看 SDK 和 CLI 的模型错误字段，不解析正常回答或工具内容。"""
    get = message.get if isinstance(message, dict) else lambda key: getattr(message, key, None)
    if get("error") == "authentication_failed" or get("api_error_status") == 401:
        raise AuthError("Claude authentication_failed")
    if get("is_error") and (is_auth(get("result")) or is_auth(get("errors"))):
        raise AuthError("Claude authentication_failed")


def is_auth(msg):
    """报错是不是 Claude 登录失效（过期、令牌被撤销）。"""
    if isinstance(msg, AuthError):
        return True
    low = str(msg or "").lower()
    if re.search(r"not logged in|please log in|authentication[_ ](?:error|failed)|oauth (?:expired|revoked|invalid)|invalid_(?:grant|token)|(?:token|credential)s? (?:has been |is )?(?:revoked|expired|invalid)|(?:invalid|expired|revoked) (?:oauth |access |refresh )?token", low):
        return True
    return any(k in low for k in ("authenticate", "/login", "codex login", "invalid api key", "invalid x-api-key")) or bool(re.search(r"\b401\b", low))


def _raise(msg):
    if is_auth(msg):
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


def sysfile(system, folder, win=oslib.WIN):
    """给 SDK 的 system_prompt。Windows 的命令行最长 3 万多字符，提示词放文件里传；别的系统直接传。"""
    if not win:
        return system
    p = Path(folder) / "system-prompt.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(system, encoding="utf-8")
    return {"type": "file", "path": str(p)}


MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}


def _user_message(prompt, images):
    blocks = [{"type": "image", "source": {"type": "base64", "media_type": MEDIA_TYPES[Path(p).suffix.lower()],
                                           "data": base64.b64encode(Path(p).read_bytes()).decode()}}
              for p in images]
    blocks.append({"type": "text", "text": prompt})
    return json.dumps({"type": "user", "message": {"role": "user", "content": blocks}}, ensure_ascii=False) + "\n"


def run_claude(prompt, system, schema, cwd, model="sonnet", timeout=180, runner=subprocess.run, images=None, key_env=None, win=oslib.WIN):
    """images：图片路径列表。有图时 prompt 和图片一起从 stdin 以 stream-json 传入；任何情况下都不给工具。"""
    head = [exe() or "claude", "-p"] + ([] if images or win else [prompt]) + (["--input-format", "stream-json"] if images else [])
    cmd = head + ["--model", model, "--tools", "", "--strict-mcp-config",
                  "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "", "--no-session-persistence",
                  "--output-format", "stream-json" if images else "json"] + (["--verbose"] if images else []) + [
                  "--json-schema", json.dumps(schema)]
    extra = {"input": _user_message(prompt, images)} if images else {"input": prompt} if win else {}
    tmp = tempfile.TemporaryDirectory() if win else None      # Windows 命令行有长度上限：提示词走文件和标准输入
    cmd += ["--system-prompt-file", sysfile(system, tmp.name, win)["path"]] if win else ["--system-prompt", system]
    if key_env:      # 用密钥：不带长期令牌
        extra["env"] = {**{k: v for k, v in os.environ.items() if k != TOKEN_ENV}, **key_env}
    elif token():
        extra["env"] = {**os.environ, TOKEN_ENV: token()}
    try:
        r = runner(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout, cwd=str(cwd), **extra)
    except subprocess.TimeoutExpired:
        raise LLMError("claude 超时")
    except OSError:
        raise LLMError("找不到 claude 命令")
    finally:
        if tmp:
            tmp.cleanup()
    try:
        out = _parse_output(r.stdout)
    except ValueError:
        _raise(f"claude 退出码 {r.returncode}: {r.stderr[-300:]}")
    check_auth(out)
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
    from . import engine
    key = engine.key_env(cfg)
    if engine.name(cfg) in engine.LOCAL_AGENTS:
        env = {k: v for k, v in env.items() if not k.startswith(("CLAUDE", "ANTHROPIC_"))}
    elif key:
        env.pop(TOKEN_ENV, None)
        env.update(key)
    elif (tok := os.environ.get(TOKEN_ENV) or token()):   # 长期令牌：claude 自己登录用
        env[TOKEN_ENV] = tok
    env["PYTHONPATH"] = str(config_mod.ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    extra = [str(Path(p).expanduser()) for p in w.get("extra_path", [])]
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env
