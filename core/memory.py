"""记忆：一条一个 Markdown 文件，放在 cfg.memory_dir，同目录 MEMORY.md 是索引。
头信息和 Claude Code 自动记忆兼容：顶层 name / description，下面嵌一个 metadata 块（两格缩进的 key: value）。"""
import hashlib
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path

from core import oslib
from core.mask import mask

FM = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.S)
LOCK_NAME = ".memory.lock"
INDEX_NAME = "MEMORY.md"
ARCHIVE_NAME = ".archive"   # 久不用的挪到这里，不再带进任何提示词，能恢复
TRASH_NAME = ".trash"     # 删掉的记忆挪到这里；load_all 只看本层 *.md，不进子目录
TYPE_ORDER = ("person", "commitment", "fact", "user", "feedback", "project", "reference")


@dataclass
class Mem:
    name: str            # 文件名去掉 .md
    type: str            # person / commitment / fact / user / feedback / project / reference
    description: str
    meta: dict = field(default_factory=dict)   # metadata 下除 type 以外的字段，值都是字符串
    body: str = ""
    path: Path | None = None
    extra: dict = field(default_factory=dict)  # name/description/metadata 以外的顶层字段（如 originSessionId），原样写回


def _one_line(s):
    return " ".join(str(s or "").split())


def _valid_name(name):
    """记忆名字：字母数字开头，只含字母数字和 _ . -；不能以 .md 结尾，也不能叫 MEMORY（不分大小写，大小写不敏感的盘上会撞索引）。"""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
        return False
    low = name.lower()
    return not low.endswith(".md") and low != INDEX_NAME[:-3].lower()


def mem_dir(cfg):
    d = Path(cfg.memory_dir)
    d.mkdir(parents=True, exist_ok=True)
    return d


def wait_dir(cfg):
    """等别人的事不算记忆，单独放；以前混在记忆目录里的顺手搬过来。"""
    d = Path(cfg.data_dir) / "waiting"
    d.mkdir(parents=True, exist_ok=True)
    moved = False
    for p in Path(cfg.memory_dir).glob("commitment-*.md"):
        if not (d / p.name).exists():
            try:
                os.replace(p, d / p.name)
                moved = True
            except FileNotFoundError:   # 另一个进程刚搬走
                pass
    if moved:
        with _locked(d):
            _rebuild(d)
    return d


def _dir_of(cfg, name):
    return wait_dir(cfg) if str(name).startswith("commitment-") else mem_dir(cfg)


@contextmanager
def _locked(d):
    """网页进程和拉取进程可能同时写记忆，同一个目录下的写入串行进行。不可重入：锁内只调不加锁的内部函数。"""
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / LOCK_NAME, os.O_CREAT | os.O_RDWR)
    try:
        oslib.lock(fd)
        yield
    finally:
        os.close(fd)


def _replace(path, text):
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _split(text, where):
    m = FM.match(text.replace("\r\n", "\n"))
    if not m:
        raise ValueError(f"{where}：开头缺少 --- 包起来的头信息")
    return m.group(1), m.group(2)


def _kv(line):
    if ":" not in line:
        return None
    k, v = line.split(":", 1)
    return k.strip(), v.strip()


FOLD_MARKS = (">", ">-", ">+", "|", "|-", "|+")


def parse(text, path=None):
    where = path or "记忆"
    fm, body = _split(text, where)
    top, meta, in_meta, folding = {}, {}, False, None
    for line in fm.splitlines():
        if not line.strip():
            continue
        if line.startswith((" ", "\t")):
            if folding:                  # YAML 折叠写法（description: >），缩进的几行拼成一行
                top[folding] = (top[folding] + " " + line.strip()).strip()
                continue
            if not in_meta:
                raise ValueError(f"{where}：头信息里有多余的缩进行")
            kv = _kv(line)
            if kv is None:
                raise ValueError(f"{where}：metadata 里的行要写成 key: value")
            meta[kv[0]] = kv[1]
            continue
        kv = _kv(line)
        if kv is None:
            raise ValueError(f"{where}：头信息的行要写成 key: value")
        in_meta = kv[0] == "metadata" and kv[1] == ""
        folding = kv[0] if kv[1] in FOLD_MARKS else None
        if not in_meta:
            top[kv[0]] = "" if folding else kv[1]
    type_ = meta.pop("type", "")
    if not type_:
        type_ = top.pop("type", "")
    name = Path(path).stem if path else top.get("name", "")
    if not name:
        raise ValueError(f"{where}：缺少 name")
    if not type_:
        raise ValueError(f"{where}：缺少 metadata.type")
    extra = {k: v for k, v in top.items() if k not in ("name", "description", "metadata")}
    return Mem(name=name, type=type_, description=top.get("description", ""), meta=meta, body=body,
               path=Path(path) if path else None, extra=extra)


def render(m):
    lines = ["---", f"name: {_one_line(m.name)}", f"description: {_one_line(m.description)}"]
    for k, v in (m.extra or {}).items():
        k = _one_line(k).replace(":", "：")
        if k and k not in ("name", "description", "metadata"):
            lines.append(f"{k}: {_one_line(v)}")
    lines += ["metadata:", f"  type: {_one_line(m.type)}"]
    for k, v in m.meta.items():
        k = _one_line(k).replace(":", "：")
        if k and k != "type":
            lines.append(f"  {k}: {_one_line(v)}")
    return "\n".join(lines) + "\n---\n" + (m.body or "")


def _load_dir(d, warn=False):
    out = {}
    for p in sorted(Path(d).glob("*.md")) if Path(d).exists() else []:
        if p.name == INDEX_NAME:
            continue
        try:
            m = parse(p.read_text(encoding="utf-8"), p)
        except (ValueError, OSError) as e:    # 坏文件跳过，不拖垮整轮；UnicodeDecodeError 也是 ValueError
            if warn:
                reason = str(e)
                if reason.startswith(f"{p}："):
                    reason = reason[len(str(p)) + 1:]
                print(f"记忆文件 {p.name} 跳过：{reason}", file=sys.stderr)
            continue
        out[m.name] = m
    return out


def load_all(cfg):
    waiting = _load_dir(wait_dir(cfg), warn=True)
    return {**_load_dir(cfg.memory_dir, warn=True), **waiting}


def slug(type_, key):
    return f"{type_}-{hashlib.sha1(str(key).encode('utf-8')).hexdigest()[:10]}"


def _clean(cfg, s):
    return mask(s, getattr(cfg, "mask_extra", ()))


def _write(cfg, d, m):
    """锁内调用：打码后原子写入，返回带 path 的 Mem。"""
    if not _valid_name(m.name):
        raise ValueError(f"记忆名字不合法：{m.name!r}")
    m = replace(m, description=_clean(cfg, m.description), body=_clean(cfg, m.body),
                meta={k: _clean(cfg, v) for k, v in m.meta.items()},
                extra={k: _clean(cfg, v) for k, v in (m.extra or {}).items()}, path=d / f"{m.name}.md")
    _replace(m.path, render(m))
    return m


def _rebuild(d):
    mems = sorted(_load_dir(d).values(),
                  key=lambda m: (TYPE_ORDER.index(m.type) if m.type in TYPE_ORDER else len(TYPE_ORDER),
                                 m.type, m.name))
    lines = [f"- [{_one_line(m.description).replace(']', '］') or m.name}]({m.name}.md) — {m.type}"
             for m in mems]
    if Path(d).name == "waiting":   # 等别人的事不建索引
        return
    _replace(Path(d) / INDEX_NAME, "\n".join(lines) + ("\n" if lines else ""))


def save(cfg, m):
    d = _dir_of(cfg, m.name)
    with _locked(d):
        saved = _write(cfg, d, m)
        _rebuild(d)
    return saved


def delete(cfg, name):
    if not _valid_name(name):
        return False
    d = _dir_of(cfg, name)
    with _locked(d):
        p = d / f"{name}.md"
        if not p.exists():
            return False
        trash = d / TRASH_NAME      # 不真删：挪进回收站，手滑了还能从这里捞回来
        trash.mkdir(exist_ok=True)
        stem, n = f"{time.strftime('%Y%m%d-%H%M%S')}-{name}", 1
        dest = trash / f"{stem}.md"
        while dest.exists():
            n += 1
            dest = trash / f"{stem}-{n}.md"
        os.replace(p, dest)
        _rebuild(d)
    return True


# ---------- 写入规则 ----------

PERSON_FIELDS = ("部门", "角色", "偏好", "备注")
FIELD_MAX = 60
STALE_DAYS = 90   # 规则这么多天没用到，页面上标「可能过时」
DESC_MAX = 60
LOG_HEADING = "## 变更记录"
LOG_RE = re.compile(r"^## 变更记录[ \t]*$", re.M)
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _date(s):
    s = str(s or "").strip()
    if not DATE_RE.fullmatch(s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _check_today(today):
    if _date(today) is None or str(today) != str(today).strip():
        raise ValueError(f"today 要写成 YYYY-MM-DD：{today!r}")
    return today


def _read(d, name):
    p = Path(d) / f"{name}.md"
    if not p.exists():
        return None
    try:
        return parse(p.read_text(encoding="utf-8"), p)
    except (ValueError, OSError):
        return None


def _person_lines(body):
    """拆成 (字段值, 其他行, 变更记录行)。字段行形如 "- 部门：xxx"。"""
    parts = LOG_RE.split(body, maxsplit=1)
    head, log = parts[0], (parts[1] if len(parts) > 1 else "")
    vals, other = {}, []
    for line in head.splitlines():
        m = re.fullmatch(r"- (\S+?)：(.*)", line.strip())
        if m and m.group(1) in PERSON_FIELDS:
            vals[m.group(1)] = m.group(2).strip()
        elif line.strip():
            other.append(line)
    return vals, other, [x for x in log.splitlines() if x.strip()]


def _person_text(name, vals, other, log):
    body = "".join(f"- {k}：{vals[k]}\n" for k in PERSON_FIELDS if k in vals)
    body += "".join(f"{x}\n" for x in other)
    if log:
        body += f"\n{LOG_HEADING}\n" + "".join(f"{x}\n" for x in log)
    return body, " · ".join([name] + [vals[k] for k in ("部门", "角色") if k in vals])[:DESC_MAX]


def _locked_fields(m):
    return {k for k in (m.meta.get("locked", "") if m else "").split(",") if k in PERSON_FIELDS}


def upsert_person(cfg, name, fields, source, today, force=False):
    """force：本人点头的，锁住的字段也改。"""
    _check_today(today)
    name = _one_line(_clean(cfg, name))[:FIELD_MAX]
    if not name:
        raise ValueError("人名为空")
    new = {}
    for k in PERSON_FIELDS:
        v = _one_line(_clean(cfg, (fields or {}).get(k, "")))[:FIELD_MAX]
        if v:
            new[k] = v
    d = mem_dir(cfg)
    mname = slug("person", name)
    with _locked(d):
        old = _read(d, mname)
        vals, other, log = _person_lines(old.body) if old else ({}, [], [])
        mine = set() if force else _locked_fields(old)   # 本人改过的字段，模型不许再改回去
        changes = []
        for k, v in new.items():
            if k in mine:
                continue
            if k in vals and vals[k] != v:
                changes.append(f"{k}：{vals[k]} → {v}")
            vals[k] = v
        log += [f"- {today} {c}" for c in changes]
        body, desc = _person_text(name, vals, other, log)
        meta = dict(old.meta) if old else {"created": today}
        meta.update(key=name, source=_one_line(source), updated=today)
        m = _write(cfg, d, Mem(name=mname, type="person", description=desc, meta=meta, body=body))
        _rebuild(d)
    return m, changes


PUNCT_RE = re.compile(r"[\s\W_]+", re.U)   # 空白和中英文标点（\W 覆盖全角标点）
RECENT_DONE_DAYS = 7
RECENT_DROPPED_DAYS = 30    # 本人说过"不办"的，一个月内模型再抽出来也不新建


def _norm(what):
    return PUNCT_RE.sub("", str(what or "")).lower()


def _dup_commitment(m, who, norm, today):
    if m.type != "commitment" or m.meta.get("who") != who:
        return False
    whats = (m.meta.get("key", "").split("|", 1)[-1], m.meta.get("orig_what", ""))   # 本人改过说法的，原来那句也算同一件
    if norm not in map(_norm, whats):
        return False
    st = m.meta.get("status")
    if st == "open":
        return True
    days = {"done": RECENT_DONE_DAYS, "dropped": RECENT_DROPPED_DAYS}.get(st)
    closed, t = _date(m.meta.get("closed")), _date(today)
    return days is not None and bool(closed and t and 0 <= (t - closed).days <= days)


def _commit_text(who, what, due, direction):
    desc = (f"答应{who}：{what}" if direction == "mine" else f"等{who}：{what}")[:DESC_MAX]
    return desc, f"- 事项：{what}\n" + (f"- 期限：{due}\n" if due else "")


def add_commitment(cfg, who, what, due, direction, source, today, at=0):
    """没说期限就空着，不替人编日子。at：看出这件事的最后一条消息的时间。"""
    _check_today(today)
    who = _one_line(_clean(cfg, who))[:FIELD_MAX]
    what = _one_line(_clean(cfg, what))
    if not who or not what:
        raise ValueError("在办事项缺少对象或内容")
    due = str(due or "").strip()
    due = due if _date(due) else ""
    direction = direction if direction in ("mine", "theirs") else "mine"
    key = f"{who}|{what}"
    d = wait_dir(cfg)
    with _locked(d):
        all_ = _load_dir(d)
        norm = _norm(what)
        if any(_dup_commitment(m, who, norm, today) for m in all_.values()):
            return None
        mname, n = slug("commitment", key), 1
        while mname in all_:          # 同一件事办完后又答应一次：换个名字，旧的留作记录
            n += 1
            mname = slug("commitment", f"{key}#{n}")
        desc, body = _commit_text(who, what, due, direction)
        meta = {"key": key, "who": who, "due": due, "direction": direction, "status": "open",
                "source": _one_line(source), "created": today}
        if at:
            meta["at"] = str(int(at))
        m = _write(cfg, d, Mem(name=mname, type="commitment", description=desc, meta=meta, body=body))
        _rebuild(d)
    return m


COMMIT_STATUSES = ("open", "done", "dropped")
ITEM_STATUS = {"done": "done", "dropped": "dropped"}


def _local_today():
    return time.strftime("%Y-%m-%d")


def set_commitment_status(cfg, name, status, today=None, why=""):
    """open / done（办完了）/ dropped（不办了）。关掉时记下 closed 日期，7 天内同一件事不再新建。"""
    if status not in COMMIT_STATUSES:
        raise ValueError(f"在办事项状态只能是 open、done 或 dropped：{status!r}")
    if not _valid_name(name):
        return False
    today = today or _local_today()
    d = wait_dir(cfg)
    with _locked(d):
        m = _read(d, name)
        if m is None or m.type != "commitment":
            return False
        meta = {**m.meta, "status": status}
        if status == "open":
            for k in ("closed", "why"):
                meta.pop(k, None)
            meta["at"] = str(int(time.time()))   # 退回以后，只有新消息才能再自动关掉它
        else:
            meta["closed"] = today
            if why:
                meta["why"] = _one_line(why)
        _write(cfg, d, replace(m, meta=meta))
        _rebuild(d)
    return True


def close_commitment(con, cfg, name, status, why=""):
    """侧栏"办完了"、命令行用：先改记忆，再把对应的跟进待办（m-<name>）一起关掉并提交。"""
    if status not in ITEM_STATUS:
        raise ValueError(f"只能关成 done 或 dropped：{status!r}")
    if not set_commitment_status(cfg, name, status, why=why):
        return False
    con.execute("update items set status=?, updated_at=?, card_by_me=0 where id=? and status in ('open','unknown')",
                (ITEM_STATUS[status], int(time.time()), f"m-{name}"))
    con.commit()
    return True


def reopen_commitment(con, cfg, name):
    """关错了，退回来；对应的跟进待办也一起打开。"""
    if not set_commitment_status(cfg, name, "open"):
        return False
    con.execute("update items set status='open', ai_done=0, closed_why='', updated_at=? where id=? and status in ('done','dropped')",
                (int(time.time()), f"m-{name}"))
    con.commit()
    return True


NOTE_TYPES = ("feedback", "fact")   # 本人的要求、规则和入口：一句话 + 为什么 + 怎么用
NOTE_RE = re.compile(r"\*\*(为什么|怎么用)\*\*：(.*)")


def note_parts(body):
    """正文拆成 {text, why, how}。"""
    out, text = {"why": "", "how": ""}, []
    for line in (body or "").splitlines():
        m = NOTE_RE.fullmatch(line.strip())
        if m:
            out["why" if m.group(1) == "为什么" else "how"] = m.group(2).strip()
        elif line.strip():
            text.append(line.strip())
    return {"text": " ".join(text), **out}


def _note_body(text, why="", how=""):
    return text + "\n" + (f"\n**为什么**：{why}\n" if why else "") + (f"\n**怎么用**：{how}\n" if how else "")


def add_fact(cfg, text, source, today, why="", how="", type_="fact"):
    _check_today(today)
    text = _clean(cfg, str(text or "")).strip()
    if not text:
        raise ValueError("事实为空")
    if type_ not in NOTE_TYPES:
        raise ValueError(f"不认识的类型：{type_!r}")
    d = mem_dir(cfg)
    mname = slug(type_, _one_line(text))
    with _locked(d):
        old = _read(d, mname)
        if old and old.meta.get("edited"):   # 同一句话的旧记忆本人已经改正过，别盖回去
            mname = slug(type_, _one_line(text) + "#2")
            old = _read(d, mname)
        meta = dict(old.meta) if old else {"created": today}
        meta.update(status="confirmed", last_used=today, source=_one_line(source))
        m = _write(cfg, d, Mem(name=mname, type=type_, description=_one_line(text)[:DESC_MAX],
                               meta=meta, body=_note_body(text, _one_line(why), _one_line(how))))
        _rebuild(d)
    return m


EDIT_TEXT_MAX = 200
EDIT_BODY_MAX = 5000


def edit(cfg, name, fields, today):
    """本人改记忆。能改的字段按类型定：人 = PERSON_FIELDS，要求和规则 = text / why / how / type，等别人的事 = what / due，其他 = description / body。
    没给的字段不动。返回 {"ok": True} 或 {"ok": False, "error": 给人看的话}。"""
    _check_today(today)
    if not isinstance(fields, dict) or not all(isinstance(v, str) for v in fields.values()):
        return {"ok": False, "error": "请求格式不对"}
    d = _dir_of(cfg, name)
    with _locked(d):
        m = _read(d, name) if _valid_name(name) else None
        if m is None:
            return {"ok": False, "error": "找不到这条记忆"}
        new, err = _edited(cfg, m, fields, today)
        if err:
            return {"ok": False, "error": err}
        new.meta["edited"] = today
        _write(cfg, d, new)
        _rebuild(d)
    return {"ok": True}


def _edited(cfg, m, f, today):
    """返回 (改好的 Mem, "") 或 (None, 错误)。"""
    meta = dict(m.meta)
    if m.type == "person":
        vals, other, log = _person_lines(m.body)
        mine = _locked_fields(m)
        for k in PERSON_FIELDS:
            if k not in f:
                continue
            v = _one_line(_clean(cfg, f[k]))
            if len(v) > FIELD_MAX:
                return None, f"{k}最多 {FIELD_MAX} 个字"
            if v == vals.get(k, ""):
                continue
            log.append(f"- {today} 本人改{k}：{vals.get(k) or '空'} → {v or '空'}")
            mine.add(k)
            vals[k] = v
            if not v:
                del vals[k]
        meta.update(updated=today)
        if mine:
            meta["locked"] = ",".join(k for k in PERSON_FIELDS if k in mine)
        body, desc = _person_text(m.meta.get("key") or m.description, vals, other, log)
    elif m.type in NOTE_TYPES:
        old = note_parts(m.body)
        text, why, how = (_one_line(f.get(k, old[k])) for k in ("text", "why", "how"))
        type_ = f.get("type", m.type)
        if type_ not in NOTE_TYPES:
            return None, "请求格式不对"
        if max(len(why), len(how)) > EDIT_TEXT_MAX:
            return None, f"为什么、怎么用各最多 {EDIT_TEXT_MAX} 个字"
        m = replace(m, type=type_)
        if not 1 <= len(text) <= EDIT_TEXT_MAX:
            return None, f"写一句话，1 到 {EDIT_TEXT_MAX} 个字"
        meta.update(status="confirmed", last_used=today)
        body, desc = _note_body(text, why, how), text[:DESC_MAX]
    elif m.type == "commitment":
        if meta.get("status") != "open":
            return None, "这件已经处理过了"
        who, _, old = meta.get("key", "").partition("|")
        who, what, due = meta.get("who") or who, _one_line(f.get("what", old)), f.get("due", meta.get("due", "")).strip()
        if not 1 <= len(what) <= EDIT_TEXT_MAX:
            return None, f"写一句话，1 到 {EDIT_TEXT_MAX} 个字"
        if due and not _date(due):
            return None, "日期不对"
        if what != old:
            meta.setdefault("orig_what", old)
        meta.update(key=f"{who}|{what}", due=due)
        desc, body = _commit_text(who, what, due, meta.get("direction"))
    else:
        desc, body = _one_line(f.get("description", m.description)), f.get("body", m.body).strip() + "\n"
        if not 1 <= len(desc) <= EDIT_TEXT_MAX:
            return None, f"标题 1 到 {EDIT_TEXT_MAX} 个字"
        if len(body) > EDIT_BODY_MAX:
            return None, f"内容最多 {EDIT_BODY_MAX} 个字"
    return replace(m, description=desc, body=body, meta=meta), ""


def touch(cfg, names, today):
    """真用到了才调（模型报了用到它）；光是带进提示词不算。"""
    _check_today(today)
    d = mem_dir(cfg)
    with _locked(d):
        hit = False
        for name in names or ():
            if not _valid_name(name):
                continue
            m = _read(d, name)
            if m is None or m.type not in (*NOTE_TYPES, "person"):
                continue
            uses = int(m.meta["uses"]) if m.meta.get("uses", "").isdigit() else 0
            _write(cfg, d, replace(m, meta={**m.meta, "last_used": today, "uses": str(uses + 1)}))
            hit = True
        if hit:
            _rebuild(d)


def idle_since(m):
    """最近一次有动静的日期：用到、改过、新记。"""
    return max((v for v in (m.meta.get(k, "") for k in ("last_used", "edited", "updated", "restored", "created")) if _date(v)), default="")


def idle_days(m, today):
    d = _date(idle_since(m))
    return (_date(today) - d).days if d else 0


def restore(cfg, name, today):
    """从归档里恢复；重新从今天起算。"""
    d = mem_dir(cfg)
    if not _valid_name(name):
        return False
    with _locked(d):
        m = _read(d / ARCHIVE_NAME, name)
        if m is None or (d / f"{name}.md").exists():
            return False
        meta = {k: v for k, v in m.meta.items() if k not in ("archived", "archived_why")}
        _write(cfg, d, replace(m, meta={**meta, "restored": today}))
        (d / ARCHIVE_NAME / f"{name}.md").unlink()
        _rebuild(d)
    return True


def _set_meta(cfg, name, **kv):
    d = _dir_of(cfg, name)
    with _locked(d):
        m = _read(d, name)
        if m is None:
            return False
        _write(cfg, d, replace(m, meta={**m.meta, **kv}))
        _rebuild(d)
    return True


FOLLOW_TITLE_MAX = 40


def follow_ups(con, cfg, now):
    """过期还没办完、也还没生成过跟进的在办事项，各生成一条跟进待办（id 为 m-<name>）。返回新生成的条数。"""
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    t = _date(today)
    mems = load_all(cfg)
    for m in mems.values():    # 跟进待办已经关了、记忆还开着（上次回写没成功）：补一次
        if m.type == "commitment" and m.meta.get("status") == "open" and m.meta.get("todo"):
            it = con.execute("select status from items where id=?", (m.meta["todo"],)).fetchone()
            if it and it["status"] in ITEM_STATUS:
                status = it["status"]
                if status == "dropped":   # 驳回理由是"已经办了"的，和 finish 一样算办完
                    fb = con.execute("select reason from feedback where item_id=? order by id desc limit 1",
                                     (m.meta["todo"],)).fetchone()
                    if fb and fb["reason"] == "已经办了":
                        status = "done"
                set_commitment_status(cfg, m.name, status, today)
                m.meta["status"] = status
    due_ones = [m for m in mems.values()
                if m.type == "commitment" and m.meta.get("status") == "open" and not m.meta.get("todo")
                and _date(m.meta.get("due")) and _date(m.meta.get("due")) < t]
    made = 0
    for m in due_ones:
        tid = f"m-{m.name}"
        cur = con.execute("""insert or ignore into items(id,kind,source,conv,channel,card,hint,title,place,action,ask,
                                 status,created_at,updated_at,last_msg_time)
            values(?,'todo','memory','','','','跟进',?,'来自 记忆 · 在办事项','到期了还没办完，去问一下或者自己办掉','',
                   'open',?,?,?)""", (tid, f"跟进：{_one_line(m.description)}"[:FOLLOW_TITLE_MAX], now, now, now))
        con.commit()        # 先落库再记到记忆里：记忆写失败了下一轮还会补上 todo 标记，不会重复建（insert or ignore）
        made += cur.rowcount
        _set_meta(cfg, m.name, todo=tid)
    return made


# ---------- 检索 ----------

CJK_RUN = re.compile(r"[一-鿿]+")
WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")    # 英文至少 3 个字符
STOP_WORDS = frozenset("the and for with this that from have are was not you your what how".split())
# 窗口里只要有一个字在这张表里，整个 2 字窗口就丢掉
STOP_CHARS = frozenset("的了是在我你他她它这那个一下吗呢吧啊么也都就和与及或")
# 太常见的两字片段，不算关键词，免得"一下""这个"把不相干的事实带进来
STOP_BIGRAMS = frozenset("一下 一个 这个 那个 什么 怎么 可以 没有 不是 就是 已经 我们 你们 他们 "
                         "是不 不能 能不 还是 如果 但是 因为 所以 现在 时候 的话 一样 需要".split())


def keywords(s):
    """中文按连续汉字切 2 字片段（滑动），含停用字的窗口丢掉；英文取 3 个字符以上的单词（小写），去掉停用词。"""
    out = set()
    for run in CJK_RUN.findall(s or ""):
        out.update(w for w in (run[i:i + 2] for i in range(len(run) - 1)) if not (set(w) & STOP_CHARS))
    out.update(w.lower() for w in WORD_RE.findall(s or ""))
    return out - STOP_BIGRAMS - STOP_WORDS


INDEX_MAX = 200
SEARCH_MAX = 5


def index_block(cfg, all_mems):
    """记忆目录：一条一行，要看全文再查。要求已经全文给了，等别人的事不算。"""
    ms = sorted((m for m in all_mems.values() if m.type not in ("feedback", "commitment")), key=lambda m: (m.type, m.name))[:INDEX_MAX]
    return "\n".join(f"- [{m.name}] {_one_line(_clean(cfg, m.description))}" for m in ms).replace("<", "＜").replace(">", "＞")


def search(cfg, q):
    """按名字或关键词查记忆全文，最多 SEARCH_MAX 条。"""
    q = _one_line(q)
    mems = {n: m for n, m in load_all(cfg).items() if m.type != "commitment"}
    if q in mems:
        hit = [mems[q]]
    else:
        ks, low = keywords(q), q.lower()
        scored = []
        for m in mems.values():
            t = f"{m.description}\n{m.body}".lower()
            n = sum(k in t for k in ks) + (3 if low and low in t else 0)
            if n:
                scored.append((-n, m.name, m))
        hit = [m for _, _, m in sorted(scored)[:SEARCH_MAX]]
    return [{"name": m.name, "type": m.type, "text": _clean(cfg, m.body).strip()} for m in hit]


def names_of(v, allowed):
    """模型报的名字 → 只留真给过它的，去重。"""
    return [n for n in dict.fromkeys(v if isinstance(v, list) else []) if isinstance(n, str) and n in allowed][:10]


def labels(all_mems, raw):
    """存的名字（JSON）→ 页面上的标签；已经删掉的不显示。"""
    try:
        names = json.loads(raw or "[]")
    except ValueError:
        return []
    return [{"name": n, "text": all_mems[n].description} for n in names_of(names, all_mems)]


def _overdue(m, today):
    if m.type != "commitment" or m.meta.get("status") != "open":
        return False
    due, t = _date(m.meta.get("due")), _date(today)
    return bool(due and t and due < t)


# ---------- 给接口和命令行用 ----------

JSON_META = ("due", "status", "who", "direction", "updated", "last_used", "source", "created", "edited", "closed", "why", "uses", "archived", "archived_why")
CLOSED_DAYS = 7


def _json_one(cfg, m, today):
    d = {"name": m.name, "type": m.type, "description": _clean(cfg, m.description), "body": _clean(cfg, m.body)}
    d.update({k: m.meta.get(k, "") for k in JSON_META})
    if m.type == "person":
        vals = _person_lines(m.body)[0]
        d["fields"] = {k: _clean(cfg, vals.get(k, "")) for k in PERSON_FIELDS}
        d["who"] = _clean(cfg, m.meta.get("key", ""))
    elif m.type in NOTE_TYPES:
        d.update({k: _clean(cfg, v) for k, v in note_parts(m.body).items()})
    elif m.type == "commitment":
        d["what"] = _clean(cfg, m.meta.get("key", "").partition("|")[2])
    d["idle"] = idle_days(m, today)
    t, last = _date(today), _date(m.meta.get("last_used")) or _date(m.meta.get("created"))
    d["stale"] = m.type == "fact" and t is not None and (last is None or (t - last).days > STALE_DAYS)
    d["overdue"] = _overdue(m, today)
    return d


def memory_json(cfg, today):
    """页面和 Agent 用：人、等别人的事（没办完的按到期日，没期限的在后；closed 是最近一周关掉的）、事实、其他。不带文件路径。"""
    mems = sorted(load_all(cfg).values(), key=lambda m: m.name)
    out = {"people": [], "commitments": [], "closed": [], "asks": [], "facts": [], "others": [], "archived": []}
    t = _date(today)
    for m in mems:
        if m.type == "person":
            out["people"].append(_json_one(cfg, m, today))
        elif m.type == "commitment":
            if m.meta.get("status") == "open":
                out["commitments"].append(_json_one(cfg, m, today))
            elif _date(m.meta.get("closed")) and t and (t - _date(m.meta["closed"])).days <= CLOSED_DAYS:
                out["closed"].append(_json_one(cfg, m, today))
        elif m.type == "feedback":
            out["asks"].append(_json_one(cfg, m, today))
        elif m.type == "fact":
            out["facts"].append(_json_one(cfg, m, today))
        else:
            out["others"].append(_json_one(cfg, m, today))
    out["archived"] = sorted((_json_one(cfg, m, today) for m in _load_dir(mem_dir(cfg) / ARCHIVE_NAME).values()), key=lambda x: x["archived"], reverse=True)
    out["people"].sort(key=lambda x: x["description"])
    out["commitments"].sort(key=lambda x: (x["due"] or "9999", x["name"]))
    out["closed"].sort(key=lambda x: (x["closed"], x["name"]), reverse=True)
    out["facts"].sort(key=lambda x: (x["last_used"], x["name"]), reverse=True)
    return out


def import_dir(cfg, src, log=print):
    """把另一个记忆目录（比如 Claude Code 的）里的 .md 搬进来。重名跳过；内容不用打码的原样复制，要打码的打码后写入。返回导入条数。"""
    d = mem_dir(cfg)
    n = 0
    with _locked(d):
        for p in sorted(Path(src).expanduser().glob("*.md")):
            if p.name == INDEX_NAME:
                continue
            name = p.stem
            if not _valid_name(name):
                log(f"跳过 {name}（名字不合法）")
                continue
            if (d / p.name).exists():
                log(f"跳过 {name}")
                continue
            try:
                text = p.read_text(encoding="utf-8")
                m = parse(text, d / p.name)
            except (ValueError, OSError):
                log(f"跳过 {name}（格式不对）")
                continue
            if _clean(cfg, text) == text:
                _replace(d / p.name, text)
            else:
                _write(cfg, d, m)
            n += 1
        _rebuild(d)
    return n
