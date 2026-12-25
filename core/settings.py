"""每个人的开关（DESIGN Q62），存在 data/settings.json。每次现读：拉取、网页是不同进程，谁改了都马上生效。"""
import json
import os
import time
from contextlib import contextmanager

from . import oslib

AUTO = ("off", "shadow", "on")             # 自动回复：关 / 影子（只记不发）/ 开
CAPS = ("todos", "go", "browser", "meetings", "mail")
LOCAL = ("go", "browser", "meetings")      # 用的是这台电脑主人的登录态和录音：借住在这台电脑上的人不能开
TODOS_OFF = "「办事情」没开，在设置里打开"
LOCK_WHY = "装到自己电脑后可开"


def path(cfg):
    return cfg.data_dir / "settings.json"


def _read(cfg):
    try:
        d = json.loads(path(cfg).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None      # 读坏了：一律按最保守的来
    return d if isinstance(d, dict) else None


def load(cfg):
    raw = _read(cfg)
    broken = raw is None
    raw = raw or {}
    out = {"rule_grants": raw.get("rule_grants") if isinstance(raw.get("rule_grants"), dict) else {},
           "rules_rev": raw.get("rules_rev"), "rule_version": raw.get("rule_version", ""),
           "auto": raw.get("auto") if raw.get("auto") in AUTO else "off",
           "disabled": raw.get("disabled") is True or broken, "auto_why": str(raw.get("auto_why") or ""),
           "verified": raw.get("verified") if isinstance(raw.get("verified"), dict) else {},
           "employee_no": str(raw.get("employee_no") or ""),
           "setup": str(raw.get("setup") or ""),              # 首次引导还差哪一步：engine / was / 空
           "engine": str(raw.get("engine") or "claude")}      # 用哪个模型，见 core/engine.py
    for k in CAPS:
        own = k in ("go", "browser") or k in cfg.config_sources
        default = not broken and (k == "todos" or (own and not cfg.guest))   # 办事情：谁都默认开
        out[k] = raw[k] if isinstance(raw.get(k), bool) else default
        if cfg.guest and k in LOCAL:
            out[k] = False
    return out


def locked(cfg, k):
    return bool(lock_why(cfg, k))


def lock_why(cfg, k):
    return LOCK_WHY if cfg.guest and k in LOCAL else ""


def go_block(cfg):
    """现在不能办的原因；能办返回空串。"""
    s = load(cfg)
    return TODOS_OFF if not s["todos"] else "" if s["go"] else "「去办」没开，在设置里打开"


@contextmanager
def write_lock(cfg):
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(cfg.data_dir / ".settings.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        oslib.lock(fd)
        yield
    finally:
        os.close(fd)


def update(cfg, **fields):
    with write_lock(cfg):
        write_locked(cfg, **fields)


def write_locked(cfg, **fields):
    """同一把锁保护开关和逐条规则的版本检查。停止自动回复后旧授权不能恢复。"""
    raw = _read(cfg) or {}
    merged = {**raw, **fields}
    if fields.get("auto") in ("off", "shadow") and "rules_rev" in raw:
        merged = {**merged, "rules_rev": "", "rule_grants": {}}
    d = {k: v for k, v in merged.items() if k != "only"}
    p = path(cfg)
    tmp = p.with_name(f".settings.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, p)


def auto_error(cfg, s):
    if s["disabled"]:
        return "账号已停用或设置读取失败"
    if cfg.guest and not (s["verified"].get("bff") and s["verified"].get("was")):
        return "先在「账号」里核对身份，并给自己发一条测试消息"
    return ""


def sources(cfg, s=None):
    """实际启用的来源：会议、邮件按开关，其余照配置。"""
    s = s or load(cfg)
    out = [x for x in cfg.config_sources if x not in ("meetings", "mail") or s[x]]
    return out + [k for k in ("meetings", "mail") if s[k] and k not in out]


def ready(cfg, s=None):
    """能不能拉消息：没停用；借住的人要先核对过账号。"""
    s = s or load(cfg)
    return not s["disabled"] and (not cfg.guest or bool(s["verified"].get("bff")))


def to_json(cfg):
    s = load(cfg)
    return {"engine": s["engine"], "auto": s["auto"], "auto_why": s["auto_why"], "disabled": s["disabled"],
            "caps": {k: {"on": s[k], "locked": locked(cfg, k), "why": lock_why(cfg, k)} for k in CAPS}}


def set_auto(cfg, mode, why=""):
    if mode not in AUTO:
        return {"ok": False, "error": "请求格式不对"}
    s = load(cfg)
    if mode == "on":
        if why_blocked := auto_error(cfg, s):
            return {"ok": False, "error": why_blocked}
        if s["auto"] == "off":
            return {"ok": False, "error": "先影子运行，看过结果再打开"}
    if mode != "off" and s["disabled"]:
        return {"ok": False, "error": "已经停用了"}
    update(cfg, auto=mode, auto_why=why, auto_at=int(time.time()))
    return {"ok": True}


def set_cap(cfg, k, on):
    if k not in CAPS or not isinstance(on, bool):
        return {"ok": False, "error": "请求格式不对"}
    if locked(cfg, k) and on:
        return {"ok": False, "error": lock_why(cfg, k)}
    update(cfg, **{k: on})
    return {"ok": True}
