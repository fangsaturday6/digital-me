"""邮箱配置：页面上填的存在仓库外的一个文件里（只有本人能读），没填的用 config.toml 的 [mail] 打底。授权码只进不出。"""
import json
import os
import re
from pathlib import Path

ADDR_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
HOST_RE = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
DEFAULTS = {"enabled": True, "address": "", "imap_host": "imap.qiye.163.com", "smtp_host": "smtp.qiye.163.com",
            "sent_folder": "", "skip_from": [], "password": ""}
NEEDS_PASSWORD = ("address", "imap_host", "smtp_host")   # 改了这些要重填授权码，免得把旧授权码发给别的服务器


def path(cfg):
    p = cfg.extra.get("mail", {}).get("settings_file") or f"~/.config/me-mail/{cfg.user}.json"
    return Path(p).expanduser()


def _saved(cfg):
    try:
        d = json.loads(path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def load(cfg):
    out = {**DEFAULTS, **{k: v for k, v in cfg.extra.get("mail", {}).items() if k in DEFAULTS and k != "password"}}
    out.update({k: v for k, v in _saved(cfg).items() if k in DEFAULTS and type(v) is type(DEFAULTS[k])})
    out["address"] = out["address"].strip().lower()
    out["skip_from"] = [s for s in out["skip_from"] if isinstance(s, str) and s.strip()]
    return out


def stamp(cfg):
    """配置文件改过没有的标记。"""
    try:
        return str(path(cfg).stat().st_mtime_ns)
    except OSError:
        return "0"


def to_json(cfg):
    s = load(cfg)
    return {k: s[k] for k in ("enabled", "address", "imap_host", "smtp_host", "skip_from")} | {"has_password": bool(s["password"])}


def save(cfg, body):
    """只改传了的字段；password 空串表示不改。"""
    now = load(cfg)
    new = {}
    for k in ("address", "imap_host", "smtp_host", "password"):
        if k in body:
            if not isinstance(body[k], str) or len(body[k]) > 256:
                return {"ok": False, "field": k, "error": "请求格式不对"}
            new[k] = body[k].strip()
    for k in ("address", "imap_host", "smtp_host"):
        if k in new:
            new[k] = new[k].lower()
    if "address" in new and not ADDR_RE.fullmatch(new["address"]):
        return {"ok": False, "field": "address", "error": "邮箱地址不对"}
    for k in ("imap_host", "smtp_host"):
        if k in new and not HOST_RE.fullmatch(new[k]):
            return {"ok": False, "field": k, "error": "服务器地址不对，只写域名"}
    if new.get("password") and not re.fullmatch(r"[\x21-\x7e]+", new["password"]):
        return {"ok": False, "field": "password", "error": "授权码里不能有空格和中文"}
    if not new.get("password"):
        new.pop("password", None)
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            return {"ok": False, "field": "enabled", "error": "请求格式不对"}
        new["enabled"] = body["enabled"]
    if "skip_from" in body:
        v = body["skip_from"]
        if not isinstance(v, list) or len(v) > 50 or not all(isinstance(x, str) and len(x) <= 100 for x in v):
            return {"ok": False, "field": "skip_from", "error": "请求格式不对"}
        new["skip_from"] = [x.strip() for x in v if x.strip()]
    if now["password"] and "password" not in new and any(k in new and new[k] != now[k] for k in NEEDS_PASSWORD):
        return {"ok": False, "field": "password", "error": "换了邮箱或服务器，要重新填授权码"}
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # 授权码和它对应的邮箱、服务器一起存：以后改 config.toml 也不会把它带去别处
    data = {**_saved(cfg), **{k: now[k] for k in NEEDS_PASSWORD}, **new}
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, p)
    return {"ok": True}
