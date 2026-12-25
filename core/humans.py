"""这台电脑上的几个人（DESIGN Q66）：列出、新建、停用、恢复、删除，以及改某个人的自动回复。
每人自己的目录、库、端口、后台进程；这里只管开关进程，不读别人的消息。"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import account, onboard, oslib, settings
from . import config as config_mod

NO_RE = re.compile(r"[A-Za-z0-9]{3,20}")
AGENTS = Path.home() / "Library" / "LaunchAgents"
CMDS = ("serve",)   # 拉取、日报都在 serve 里（常驻化第 6 阶段），pull/report 两个旧任务只在 stop 里顺手清掉


def _run(args):
    return subprocess.run(args, capture_output=True, timeout=20)


def _label(user, cmd):
    return f"com.{user}.me.{cmd}"


def start(cfg, cmds=CMDS, run=_run):
    if oslib.WIN:      # Windows 上由 core/start.py 看着，几秒内会起来
        return True
    AGENTS.mkdir(parents=True, exist_ok=True)
    (Path.home() / "Library" / "Logs" / "me").mkdir(parents=True, exist_ok=True)
    ok = True
    for c in cmds:
        label = _label(cfg.user, c)
        dst = AGENTS / f"{label}.plist"
        shutil.copyfile(cfg.home / "launchd" / f"{label}.plist", dst)
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"])
        ok = run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(dst)]).returncode == 0 and ok
    return ok


def stop(cfg, run=_run):
    if oslib.WIN:      # 标了停用，core/start.py 会把它停掉
        return
    for c in ("pull", "report", "serve"):
        label = _label(cfg.user, c)
        (AGENTS / f"{label}.plist").unlink(missing_ok=True)
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"])


def users(root=None):
    out = []
    for d in onboard._users(config_mod.ROOT if root is None else root):
        try:
            out.append(config_mod.load(d.name, root=root))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def get(user, root=None):
    return next((c for c in users(root) if c.user == user), None)


def _state(cfg):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{cfg.port}/api/state", timeout=1) as r:
            d = json.loads(r.read())
        return d if d.get("user") == cfg.user else None    # 端口被别的程序占了不算
    except (OSError, ValueError, AttributeError):
        return None


def _one(cfg, state):
    s, st = settings.load(cfg), None
    if not s["disabled"]:
        st = state(cfg)
    c = (st or {}).get("counts") or {}
    return {"id": cfg.user, "name": cfg.me, "port": cfg.port, "guest": cfg.guest, "disabled": s["disabled"], "up": st is not None,
            "ready": settings.ready(cfg, s), "auto": s["auto"], "auto_why": s["auto_why"],
            "bad": not s["disabled"] and (st is None or bool((st or {}).get("last_error"))),
            "todo": int(c.get("todos") or 0) + int(c.get("replies") or 0)}


def list_json(root=None, state=_state):
    us = users(root)
    with ThreadPoolExecutor(8) as ex:
        out = list(ex.map(lambda c: _one(c, state), us))
    return sorted(out, key=lambda x: (x["guest"], x["disabled"], x["port"]))


def create(name, employee_no, root=None, starter=start):
    root = config_mod.ROOT if root is None else root
    name, no = str(name or "").strip(), str(employee_no or "").strip()
    if not name or len(name) > 20 or re.search(r"[\r\n@]", name):
        return {"ok": False, "field": "name", "error": "姓名填得不对"}
    if not NO_RE.fullmatch(no):
        return {"ok": False, "field": "employee_no", "error": "工号只有字母和数字"}
    user = no.lower()
    if any(settings.load(c)["employee_no"].lower() == user or c.user.lower() == user for c in users(root)):
        return {"ok": False, "field": "employee_no", "error": "这个人已经有了"}
    r = onboard.init(root, user, name, at_me=(f"@{name}",), creds_files=(str(account.default_path(user)),), guest=True)
    if not r["ok"]:
        return {**r, "field": "name"}
    cfg = config_mod.load(user, root=root)
    settings.update(cfg, employee_no=no, auto="shadow")
    if not starter(cfg):      # 拉取由 serve 自己等账号核对过再开
        return {"ok": False, "id": user, "port": r["port"], "error": "建好了，但后台没起来，在列表里点启动"}
    return {"ok": True, "id": user, "port": r["port"]}


def _guest(user, root):
    cfg = get(user, root)
    if not cfg:
        return None, {"ok": False, "error": "找不到这个人"}
    if not cfg.guest:
        return None, {"ok": False, "error": "电脑主人不能在这里停用"}
    return cfg, None


def disable(user, root=None, stopper=stop):
    """停后台、删 Key，数据留着。"""
    cfg, err = _guest(user, root)
    if err:
        return err
    settings.update(cfg, disabled=True, auto="off", verified={})
    for f in cfg.creds_files:
        p = Path(f).expanduser()
        if p == account.default_path(user):     # 只删这里建的那个
            p.unlink(missing_ok=True)
    from . import mail_settings
    mail_settings.path(cfg).unlink(missing_ok=True)
    stopper(cfg)
    return {"ok": True}


def enable(user, root=None, starter=start):
    cfg = get(user, root)
    if not cfg:
        return {"ok": False, "error": "找不到这个人"}
    if cfg.guest and settings.load(cfg)["disabled"]:
        settings.update(cfg, disabled=False, auto="shadow", auto_why="")
        cfg = config_mod.load(user, root=root)
    return {"ok": True, "port": cfg.port} if starter(cfg) else {"ok": False, "error": "后台没起来"}


def delete(user, root=None, trash=None, stopper=stop):
    """先停用才能删；整个目录移到废纸篓。"""
    cfg, err = _guest(user, root)
    if err:
        return err
    if not settings.load(cfg)["disabled"]:
        return {"ok": False, "error": "先停用"}
    stopper(cfg)
    trash = Path(trash) if trash else root_trash(cfg) if oslib.WIN else Path.home() / ".Trash"
    trash.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(cfg.home), str(trash / f"me-{user}-{time.strftime('%Y%m%d-%H%M%S')}"))
    except OSError:
        return {"ok": False, "error": "没删成，稍后再试"}
    return {"ok": True}


def root_trash(cfg):
    """Windows 的回收站不能直接往里放文件：挪到 users 旁边的「已删除」。"""
    return cfg.home.parent.parent / "已删除"


def set_auto(user, mode, root=None):
    cfg = get(user, root)
    return settings.set_auto(cfg, mode) if cfg else {"ok": False, "error": "找不到这个人"}
