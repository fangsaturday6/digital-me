"""账号（DESIGN Q65）：这个人自己的两个 Key，存在仓库外只有本机用户能读的文件里，只进不出。
云坊 Key 用「我的信息」核对是不是本人；WAS Key 看设备就绪，再给自己发一条测试消息。换了 Key 要重新核对。"""
import hashlib
import os
import re
import time
from pathlib import Path

from . import config as config_mod
from . import people, settings

KEYS = {"bff": "BFF_KEY", "was": "WAS_API_KEY"}
KEY_RE = re.compile(r"[\x21-\x7e]{8,512}")
DEVICE = {"unbound": "WAS 里还没有给这个账号分配设备", "unavailable": "设备不在线，或者被暂停了"}


def default_path(user):
    return config_mod.KEYS / f"{user}.env"


def _fp(v):
    return hashlib.sha256(v.encode()).hexdigest()[:16] if v else ""


def to_json(cfg):
    env, s = config_mod.creds(cfg), settings.load(cfg)
    v = s["verified"]
    return {"me": cfg.me, "employee_no": s["employee_no"], "guest": cfg.guest,
            "bff": {"has": bool(env.get("BFF_KEY")), "ok": bool(v.get("bff")) and v.get("bff") == _fp(env.get("BFF_KEY"))},
            "was": {"has": bool(env.get("WAS_API_KEY")), "ok": bool(v.get("was")) and v.get("was") == _fp(env.get("WAS_API_KEY")),
                    "tested": bool(v.get("test")) and v.get("test") == _fp(env.get("WAS_API_KEY"))}}


def key_file(cfg):
    """页面上填的 Key 存哪：每人一个文件，config.creds 总会读它。别的凭证文件是本人自己维护的，不动。"""
    return default_path(cfg.user)


def write_keys(cfg, new):
    """合并写进 key_file（0600）；值是空串就删掉那一项。"""
    if not new:
        return
    p = key_file(cfg)
    merged = {k: v for k, v in {**config_mod.read_env(p), **new}.items() if v}
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("".join(f"{k}='{v}'\n" for k, v in merged.items()))
    os.replace(tmp, p)


def check_bff(cfg, key, call=people.call):
    """这个云坊 Key 是不是本人的。返回 (错误, 本人信息)。"""
    try:
        info = call(cfg, "get-my-info", {}, key=key)["user_info"]
    except Exception as e:  # noqa: BLE001
        return ("云坊 Key 不对或没权限" if "NoPermission" in str(e) else "现在连不上公司内网，稍后再试"), None
    no = settings.load(cfg)["employee_no"]
    if not no or str(info.get("work_code") or "") != no or str(info.get("name") or "") != cfg.me:
        return f"这个云坊 Key 不是{cfg.me}（{no}）的", None
    return "", info


def save(cfg, body, call=people.call):
    """填 Key：先核对再存。空串表示不改。"""
    if not cfg.guest:
        return {"ok": False, "error": "这个账号的 Key 在本机文件里配，不在这里改"}
    new = {}
    for k, name in KEYS.items():
        v = body.get(k, "")
        if not isinstance(v, str) or (v.strip() and not KEY_RE.fullmatch(v.strip())):
            return {"ok": False, "field": k, "error": "Key 的格式不对"}
        if v.strip():
            new[name] = v.strip()
    ver = dict(settings.load(cfg)["verified"])
    env = config_mod.creds(cfg)
    key = new.get("BFF_KEY") or env.get("BFF_KEY")
    if not key:
        return {"ok": False, "field": "bff", "error": "先填云坊 Key"}
    err, info = check_bff(cfg, key, call)
    if err:
        return {"ok": False, "field": "bff", "error": err}
    p = Path(cfg.creds_files[-1]).expanduser()
    merged = {**config_mod.read_env(p), **new}
    if new:
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("".join(f"{k}='{v}'\n" for k, v in merged.items()))
        os.replace(tmp, p)
    ver.update(bff=_fp(key), qw=str(info.get("qw_id") or ""))
    if "WAS_API_KEY" in new and _fp(new["WAS_API_KEY"]) != ver.get("was"):
        ver.pop("was", None)
        ver.pop("test", None)
        if settings.load(cfg)["auto"] == "on":
            settings.set_auto(cfg, "shadow")
    settings.update(cfg, verified=ver)
    if ver["qw"]:
        cfg.wecom["me_ids"] = sorted({*cfg.wecom.get("me_ids", []), ver["qw"]})
    return {"ok": True}


def test_send(cfg, wecom):
    """给自己发一条测试消息：本人点了才发。"""
    env = config_mod.creds(cfg)
    no = settings.load(cfg)["employee_no"]
    if not env.get("WAS_API_KEY"):
        return {"ok": False, "field": "was", "error": "先填 WAS Key"}
    if not settings.load(cfg)["verified"].get("bff"):
        return {"ok": False, "field": "bff", "error": "先核对云坊 Key"}
    try:
        r = wecom._was(env, "GET", "/api/v1/open/devices?check_readiness=true")
        rd = (r.get("data") or {}).get("readiness") or {}
    except Exception:  # noqa: BLE001
        return {"ok": False, "field": "was", "error": "WAS Key 不对，或者现在连不上"}
    if rd.get("ready") is not True:
        why = DEVICE.get(rd.get("device_status")) or ("企微没登录" if rd.get("wecom_login_status") != "logged_in" else "发送条件还没齐")
        return {"ok": False, "field": "was", "error": why}
    r = wecom._send(env, {"recipient_employee_no": no, "recipient_type": "person"}, cfg.me, f"me 测试消息 {time.strftime('%H:%M')}，收到就说明账号接好了")
    if not r["ok"]:
        return {"ok": False, "field": "was", "error": r["error"]}
    st = r.get("status")
    for _ in range(8):
        if st in ("sent", "success", "failed", "uncertain"):
            break
        time.sleep(2)
        st = wecom.track(r["ext_id"]) or st
    if st not in ("sent", "success"):
        return {"ok": False, "field": "was", "error": "测试消息没确认发出，去企微里看一眼"}
    ver = dict(settings.load(cfg)["verified"])
    ver["test"] = _fp(env["WAS_API_KEY"])
    settings.update(cfg, verified=ver)
    return {"ok": True}


def confirm(cfg):
    """本人说测试消息是从自己的企微发出来的：WAS 查不到 Key 主人是谁，只能由本人认。"""
    ver = dict(settings.load(cfg)["verified"])
    key = _fp(config_mod.creds(cfg).get("WAS_API_KEY"))
    if not key or ver.get("test") != key:
        return {"ok": False, "field": "was", "error": "先发一条测试消息"}
    ver["was"] = key
    settings.update(cfg, verified=ver)
    return {"ok": True}
