"""提议：新规则、新技能、放权升级。都等本人拍板；接受了才改技能，拒绝过的同一条不再提。"""
import hashlib
import json
import time

from . import cards as cards_mod
from . import memory as memory_mod
from . import store


def _pid(kind, key):
    return f"p-{kind}-" + hashlib.sha1(f"{kind}|{key}".encode()).hexdigest()[:10]


def add(con, kind, card, title, body, key, now=None):
    """同一个 key 只提一次（拒绝过的也不再提）。返回新提议的 id；已经有了返回 None。调用方负责 commit。"""
    pid = _pid(kind, key)
    cur = con.execute("insert or ignore into proposals(id,kind,card,title,body,status,created_at) "
                      "values(?,?,?,?,?,'open',?)",
                      (pid, kind, card or "", title, json.dumps(body, ensure_ascii=False), int(now or time.time())))
    return pid if cur.rowcount else None


def has_open(con, kind, card):
    return con.execute("select 1 from proposals where kind=? and card=? and status='open'",
                       (kind, card)).fetchone() is not None


def list_open(con):
    out = []
    for r in con.execute("select * from proposals where status='open' order by created_at, id"):
        d = dict(r)
        d["body"] = json.loads(d["body"] or "{}")
        out.append(d)
    return out


def _get(con, pid):
    return con.execute("select * from proposals where id=?", (pid,)).fetchone()


MEMORY_FIELDS = ("text", "why", "how", "type", "部门", "角色", "偏好", "备注")


def _apply_memory(cfg, body, fields, source, today):
    """记忆提议落到文件。fields：本人改过再记的字段。返回错误，没错返回空串。"""
    f, typ, name = dict(fields), body["type"], body.get("name") or ""
    if body["op"] == "drop":
        return "" if memory_mod.delete(cfg, name) else "这条记忆已经不在了"
    if typ == "person":
        vals = {"角色": body.get("role", ""), "备注": body.get("note", "")}
        vals = {k: v for k, v in {**vals, **{k: v for k, v in f.items() if k in memory_mod.PERSON_FIELDS}}.items() if v}
        memory_mod.upsert_person(cfg, body["text"], vals, source, today, force=True)
        return ""
    v = {**{k: body.get(k, "") for k in ("text", "why", "how", "type")}, **{k: f[k] for k in ("text", "why", "how", "type") if k in f}}
    if not 1 <= len(" ".join(v["text"].split())) <= memory_mod.EDIT_TEXT_MAX or max(len(v["why"]), len(v["how"])) > memory_mod.EDIT_TEXT_MAX:
        return f"每格最多 {memory_mod.EDIT_TEXT_MAX} 个字，第一格不能空"
    if v["type"] not in memory_mod.NOTE_TYPES:
        return "请求格式不对"
    if body["op"] == "edit":
        r = memory_mod.edit(cfg, name, v, today)
        return "" if r["ok"] else "这条记忆已经不在了" if r["error"] == "找不到这条记忆" else r["error"]
    memory_mod.add_fact(cfg, " ".join(v["text"].split()), source, today, why=v["why"], how=v["how"], type_=v["type"])
    return ""


def accept(con, cfg, all_cards, pid, now=None, text=None, fields=None):
    """text：只对事实有用，本人改过再记的那句话。fields：记忆提议用，同理。"""
    now = int(now or time.time())
    p = _get(con, pid)
    if not p:
        return {"ok": False, "error": "找不到这条提议"}
    if p["status"] != "open":
        return {"ok": False, "error": "这条提议已经处理过了"}
    body = json.loads(p["body"] or "{}")
    if p["kind"] == "fact" and text is not None:
        body["fact"] = " ".join(text.split())
        if not 1 <= len(body["fact"]) <= memory_mod.EDIT_TEXT_MAX:
            return {"ok": False, "error": f"写一句话，1 到 {memory_mod.EDIT_TEXT_MAX} 个字"}
    if p["kind"] in ("rule", "upgrade") and p["card"] not in all_cards:
        return {"ok": False, "error": "这个技能已经不在了"}
    if p["kind"] == "inherit" and body.get("name") not in all_cards:
        return {"ok": False, "error": "团队里已经没有这个技能了"}
    if not con.execute("update proposals set status='accepted', decided_at=? where id=? and status='open'",
                       (now, pid)).rowcount:
        con.rollback()
        return {"ok": False, "error": "这条提议已经处理过了"}
    created = None
    try:
        if p["kind"] == "rule" and all_cards[p["card"]].team:   # 团队技能先复制成个人技能
            from . import team as team_mod
            all_cards[p["card"]] = team_mod.adopt(cfg, all_cards[p["card"]])
        if p["kind"] == "rule":
            cards_mod.append_rule(all_cards[p["card"]], body["rule"])
        elif p["kind"] == "upgrade":
            from . import perms
            perms.set_start(cfg, p["card"], True)
            store.meta_set(con, f"level_changed:{p['card']}", now)
        elif p["kind"] == "inherit":   # 团队技能复制成个人技能，等级 0；个人已有同名技能就什么都不用做
            from . import team as team_mod
            team_mod.adopt(cfg, all_cards[body["name"]])
        elif p["kind"] == "fact":
            memory_mod.add_fact(cfg, body["fact"], f"proposal {pid}", time.strftime("%Y-%m-%d", time.localtime(now)))
        elif p["kind"] == "memory":
            err = _apply_memory(cfg, body, fields or {}, f"proposal {pid}", time.strftime("%Y-%m-%d", time.localtime(now)))
            if err:
                con.rollback()
                return {"ok": False, "error": err}
        elif p["kind"] == "card":
            ids = [i for i in body.get("item_ids", []) if isinstance(i, str)]
            if ids:   # 只把还没处理完的活挂到新技能上；已经记下的反馈不改挂。先改库，再写文件
                con.execute(f"update items set card=?, hint='' where id in ({','.join('?' * len(ids))}) "
                            "and status in ('open','unknown')", (body["name"], *ids))
            created = cards_mod.create_card(cfg.cards_dir, body["name"], body["title"], body["when"], body["how"],
                                            body.get("rules", []), body.get("examples", []))
        else:
            raise cards_mod.CardError("不认识的提议")
    except cards_mod.CardError as e:
        con.rollback()
        return {"ok": False, "error": str(e)}
    except (ValueError, OSError, KeyError):
        con.rollback()
        if p["kind"] in ("fact", "memory"):
            return {"ok": False, "error": "记忆没写上"}
        return {"ok": False, "error": "改技能没成功，技能文件可能写坏了"}
    except Exception:
        con.rollback()
        raise
    try:
        con.commit()
    except Exception:
        if created is not None:
            created.path.unlink(missing_ok=True)
        con.rollback()
        raise
    return {"ok": True}


def reject(con, pid, now=None):
    now = int(now or time.time())
    p = _get(con, pid)
    if not p:
        return {"ok": False, "error": "找不到这条提议"}
    if not con.execute("update proposals set status='rejected', decided_at=? where id=? and status='open'",
                       (now, pid)).rowcount:
        con.rollback()
        return {"ok": False, "error": "这条提议已经处理过了"}
    if p["kind"] == "upgrade":   # "再看看"：之后要重新攒满 10 次原样采纳
        store.meta_set(con, f"upgrade_snooze:{p['card']}", json.loads(p["body"] or "{}").get("feedback_id", 0))
    con.commit()
    return {"ok": True}
