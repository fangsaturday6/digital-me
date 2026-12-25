"""公司通讯录：谁在哪个部门（DESIGN Q63）。接口只能按部门查直属员工，所以一天整份拉一次，存在 data/people.json。
查不到部门就是查不到，不猜。"""
import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config as config_mod
from .http import http_text

TTL = 86400
RETRY = 1800
STALE = 7 * 86400      # 超过这么久没更新成，就当没有
TOKEN = "ICKEY_OPS_AI_OPS_BFF_TOKEN"
API = "http://ai-ops-api.ickey.com.cn"      # 没装公司命令行工具时直接连；config.toml [directory] url 能换
PATHS = {"get-my-info": "/user/staff/get-my-info", "get-user-list": "/user/staff/get-user-list",
         "get-department-list": "/user/department/get-department-list"}


SHARED = ("get-user-list", "get-department-list")     # 只有这两个只读接口能借别人的 Key


def _lender(cfg):
    user = cfg.extra.get("directory", {}).get("user")
    return config_mod.load(user, root=cfg.home.parent.parent) if user else cfg


def call(cfg, method, data, key=None, timeout=20):
    """用这个人自己的云坊 Key 查（环境变量优先于本机命令行的登录）。查员工和部门可以改用别人的 Key：
    config.toml 写 [directory] user = "谁"，要那个人点过头；核对身份（get-my-info）永远用自己的。"""
    extra = [str(Path(p).expanduser()) for p in ["~/.local/bin", *cfg.extra.get("work", {}).get("extra_path", [])]]
    key = key or config_mod.creds(_lender(cfg) if method in SHARED else cfg).get("BFF_KEY")
    if not key:
        raise RuntimeError("缺少云坊 Key")
    path = os.pathsep.join(extra + [os.environ.get("PATH", "")])
    cli = shutil.which("ickey-ops-cli", path=path)
    if not cli:
        url = str(cfg.extra.get("directory", {}).get("url") or API).rstrip("/")
        return _data(json.loads(http_text("POST", url + PATHS[method], {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                                          data, timeout=timeout)))
    # 命令要调 /usr/sbin/ioreg 解凭证，launchd 的 PATH 里没有这个目录
    env = {**os.environ, "PATH": os.pathsep.join(extra + [os.environ.get("PATH", ""), "/usr/sbin"]), TOKEN: key}
    p = subprocess.run([cli, "ai-ops-bff", "user", method, "--data", json.dumps(data, ensure_ascii=False)],
                       capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    if p.returncode:
        raise RuntimeError(f"通讯录命令退出码 {p.returncode}")
    return _data(json.loads(p.stdout)["data"])


def _data(r):
    if r.get("err_code") != "Com:Success":
        raise RuntimeError(f"通讯录返回 {r.get('err_code')}")
    return r["data"]


def path(cfg):
    return cfg.data_dir / "people.json"


def build(cfg, fetch=call, workers=8):
    depts = fetch(cfg, "get-department-list", {})["list"]
    by = {d["guid"]: d for d in depts}

    def full(d):
        out, seen = [], set()
        while d and d["guid"] not in seen:
            seen.add(d["guid"])
            out.append(str(d["department_name"]))
            d = by.get(d["puid"])
        return "/".join(reversed(out))

    def members(d):
        out, page = [], 1
        while True:
            r = fetch(cfg, "get-user-list", {"guid": d["guid"], "state": 1, "page": page, "page_size": 100})
            got = r.get("list") or []
            out += got
            if not got or len(out) >= int(r.get("total") or 0):
                return full(d), out
            page += 1
    people = {}
    with ThreadPoolExecutor(workers) as ex:
        for dept, rows in ex.map(members, depts):
            for x in rows:
                if not x.get("work_code"):
                    continue
                p = people.setdefault(x["work_code"], {"name": x.get("name") or "", "no": x["work_code"],
                                                      "qw": (x.get("qw_id") or "").casefold(), "depts": []})
                if dept not in p["depts"]:
                    p["depts"].append(dept)
    if not people:
        raise RuntimeError("通讯录是空的")
    return list(people.values())


def _load(cfg):
    try:
        d = json.loads(path(cfg).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def refresh(cfg, now=None, fetch=call, log=print):
    """一天一次；没拉成就留着旧的，半小时后再试。"""
    now = int(now or time.time())
    d = _load(cfg)
    if (d.get("at") and now - int(d["at"]) < TTL) or (d.get("tried") and now - int(d["tried"]) < RETRY):
        return False
    try:
        d = {"at": now, "tried": now, "people": build(cfg, fetch)}
        log(f"通讯录更新：{len(d['people'])} 人")
        ok = True
    except Exception as e:  # noqa: BLE001
        log(f"通讯录没更新成：{type(e).__name__}: {e}")
        d["tried"], ok = now, False
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    tmp = path(cfg).with_name(f".people.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, path(cfg))
    return ok


def _plain(n):
    return re.sub(r"(?<=[^\d\s(（])\s*(\d+|[(（][^()（）]*[)）])$", "", str(n or "").strip())


class Directory:
    def __init__(self, cfg, now=None):
        d = _load(cfg)
        fresh = int(now or time.time()) - int(d.get("at") or 0) < STALE
        self.rows = d.get("people") or [] if fresh else []

    def find(self, sender_no, name):
        """发消息的人：有企微账号只按账号认；没有才按姓名，重名就不认。"""
        if sender_no:
            q = str(sender_no).casefold()
            got = [p for p in self.rows if p["qw"] == q]
        else:
            got = [p for p in self.rows if p["name"] == name] or [p for p in self.rows if p["name"] and _plain(p["name"]) == name]
        return got[0] if len(got) == 1 else None
