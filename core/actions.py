"""执行动作，并顺手记反馈。网页、命令行、自动执行都走这里，保证每个动作都有同一个接口。"""
import sys
import threading
import time
import traceback

from . import connectors, feedback, perms, store
from . import memory as memory_mod


def _settle(con, item_id, **fields):
    """按占用条件写回结果。这一行已被别人改过（不再是 sending）时，只记下发送的事实，不动状态。"""
    sets = ", ".join(f"{k}=?" for k in fields)
    if con.execute(f"update items set {sets} where id=? and status='sending'", (*fields.values(), item_id)).rowcount:
        return True
    cur = store.get_item(con, item_id)
    if (cur and cur["status"] == "unknown" and fields.get("status") == "sent"
            and con.execute("update items set status='sent', ask='', ext_id=?, sent_text=?, send_status=? "
                            "where id=? and status='unknown'",
                            (fields.get("ext_id"), fields.get("sent_text"), fields.get("send_status"),
                             item_id)).rowcount):
        return True  # 发送途中被转成"结果未确认"，其实已经发出去了
    facts = {k: v for k, v in fields.items() if k in ("sent_text", "ext_id", "send_status")}
    if facts:
        store.update_item(con, item_id, **facts)
    return False


def send(con, cfg, conns, all_cards, item_id, text=None, auto=False, track=True, recheck=None):
    """auto：按规则自动发（core/autoreply.py），recheck 是它的几道保险，返回不能发的理由，能发返回空串。"""
    it = store.get_item(con, item_id)
    if not it:
        return {"ok": False, "error": "找不到这条"}
    if it["kind"] != "reply" or it["status"] != "open":
        return {"ok": False, "error": "这条已经处理过了"}
    if not it["to_name"]:
        return {"ok": False, "error": "这个没法直接发，要去企微里回"}
    use_draft = text is None
    text = it["draft"] if use_draft else text
    if not (text or "").strip():
        return {"ok": False, "error": "回复是空的"}
    conn = conns[it["source"]]
    now = int(time.time())
    claimed = con.execute("update items set status='sending', updated_at=? where id=? and status='open'",
                          (now, item_id))
    con.commit()
    if claimed.rowcount != 1:
        return {"ok": False, "error": "这条已经处理过了"}
    it = store.get_item(con, item_id)
    if auto:  # 占用期间提醒、保险都可能变了，重新判
        if (it["ask"] or "").strip():
            _settle(con, item_id, status="open", updated_at=now)
            con.commit()
            return {"ok": False, "error": "需要本人拍板，没有自动发"}
        why = recheck() if recheck else ""
        if why:
            _settle(con, item_id, status="open", updated_at=now)
            con.commit()
            return {"ok": False, "error": why}
        if recheck is None:
            _settle(con, item_id, status="open", updated_at=now)
            con.commit()
            return {"ok": False, "error": "自动发要经过自动回复的保险"}
    if use_draft:  # 占用期间草稿可能被换掉，发占用后的这份
        text = it["draft"]
        if not (text or "").strip():
            _settle(con, item_id, status="open", updated_at=now)
            con.commit()
            return {"ok": False, "error": "回复是空的"}
    try:
        r = conn.act("send_text", con, it, text)
    except BaseException:
        _settle(con, item_id, status="unknown", sent_text=text, auto=int(auto), updated_at=now,
                ask=f"发送结果没确认，先去{connectors.app_of(it['source'])}里看一眼")
        con.commit()
        raise
    if r.get("unknown"):
        _settle(con, item_id, status="unknown", sent_text=text, auto=int(auto), updated_at=now,
                ask=f"发送结果没确认，先去{connectors.app_of(it['source'])}里看一眼")
        con.commit()
        return {"ok": False, "error": r["error"]}
    if not r["ok"]:
        _settle(con, item_id, status="open", updated_at=now)
        con.commit()
        return {"ok": False, "error": r["error"]}
    try:
        mine = _settle(con, item_id, status="sent", sent_text=text, ext_id=r["ext_id"], send_status=r.get("status"),
                       auto=int(auto), updated_at=now)
        if mine and not auto and it["send_status"] != "failed":  # 补发不重复记反馈
            outcome = "adopted" if text.strip() == (it["draft"] or "").strip() else "edited"
            feedback.record(con, it, outcome, before=it["draft"], after=text, now=now)
            feedback.apply(con, all_cards, it, outcome)
        con.commit()
    except Exception:  # noqa: BLE001  消息已经发出去了，记账失败也不能让调用方以为没发
        traceback.print_exc()
        return {"ok": False, "sent": True, "message_id": r["ext_id"], "error": "已经发出去了，但没记上，别重发"}
    if track:
        threading.Thread(target=track_send, args=(cfg, conn, item_id, r["ext_id"]), daemon=True).start()
    return {"ok": True, "message_id": r["ext_id"]}


def track_send(cfg, conn, item_id, ext_id, sleep=time.sleep, tries=10):
    for _ in range(tries):
        sleep(6)
        st = conn.track(ext_id)
        if st is None:
            continue
        con = store.connect(cfg.db_path)
        try:
            apply_track(con, item_id, ext_id, st)
        finally:
            con.close()
        if st in ("sent", "success", "failed", "uncertain"):
            return


def apply_track(con, item_id, ext_id, st):
    """把投递结果写回；只认当前这次发送（ext_id 对得上、还是 sent）。"""
    if st == "failed" and ext_id:
        con.execute("update auto_log set status='undelivered' where ext_id=? and status='sent'", (ext_id,))
    if st == "failed":  # 没发出去：退回待确认，可以再发一次
        con.execute("update items set send_status='failed' where id=? and ext_id=? and status='sent' and archived=1 "
                    "and coalesce(send_status,'')!='corrected'",
                    (item_id, ext_id))  # 存档行只记结果，不动状态和草稿
        con.execute("update items set status='open', send_status='failed', ask='上次没发出去，可以再发一次', "
                    "draft=coalesce(sent_text, draft) where id=? and ext_id=? and status='sent' and archived=0 "
                    "and coalesce(send_status,'')!='corrected'", (item_id, ext_id))
    else:
        con.execute("update items set send_status=? where id=? and ext_id=? and status='sent' "
                    "and coalesce(send_status,'')!='corrected'",
                    (st, item_id, ext_id))
    con.commit()


def track_pending(con, conns, now, log=lambda *_: None):
    """补跟踪：近 30 分钟内发出、还没有终态的项，各查一次投递结果。"""
    con.execute("update items set status='unknown', ask='发送中断，结果没确认，先去' || "
                "case source when 'mail' then '邮箱' else '企微' end || '里看一眼' "
                "where status='sending' and updated_at<?", (now - 300,))
    con.commit()
    rows = con.execute(
        "select id, source, ext_id from items where status='sent' and ext_id is not null and ext_id!='' "
        "and coalesce(send_status,'') not in ('sent','success','failed','uncertain','corrected') "
        "and updated_at>?", (now - 1800,)).fetchall()
    for r in rows:
        conn = conns.get(r["source"])
        if not conn:
            continue
        try:
            st = conn.track(r["ext_id"])
        except Exception as e:  # noqa: BLE001
            log(f"查 {r['id']} 的投递结果失败：{e}")
            continue
        if st is not None:
            apply_track(con, r["id"], r["ext_id"], st)


def _plan_not_done(con, item_id):
    """这件活最近一次"让它去办"有写操作、但没办成（不管是没批、被拦、还是失败）。"""
    r = con.execute("select status, plan from runs where item_id=? order by id desc limit 1", (item_id,)).fetchone()
    return bool(r) and r["status"] != "done" and (r["plan"] or "[]") != "[]"


def finish(con, all_cards, item_id, how, reason="", cfg=None):
    """how: done（办完了）/ drop（驳回）/ wrong（自动做的这条做错了）。"""
    it = store.get_item(con, item_id)
    if not it:
        return {"ok": False, "error": "找不到这条"}
    now = int(time.time())
    if how == "wrong":
        if not it["auto"]:
            return {"ok": False, "error": "这条不是它自己做的"}
        if it["send_status"] == "corrected":
            return {"ok": False, "error": "已经记过了"}
        feedback.record(con, it, "corrected", reason=reason, before=it["sent_text"] or "", now=now)
        demoted = feedback.apply(con, all_cards, it, "corrected")
        store.update_item(con, item_id, send_status="corrected", updated_at=now)
        con.commit()
        return {"ok": True, "demoted": demoted}
    if it["status"] not in ("open", "unknown"):
        return {"ok": False, "error": "这条已经处理过了"}
    if how in ("done", "drop"):
        r = con.execute("select id, status from runs where item_id=? order by id desc limit 1", (item_id,)).fetchone()
        if r and r["status"] == "queued":   # 还没开始办（比如暂停中）：直接作废，让本人关
            if not con.execute("update runs set status='stale', updated_at=?, ended_at=? where id=? and status='queued'",
                               (now, now, r["id"])).rowcount:
                r = con.execute("select id, status from runs where item_id=? order by id desc limit 1", (item_id,)).fetchone()
        if r and r["status"] == "running":
            con.rollback()
            return {"ok": False, "error": "它正在办，等它办完再说"}
    new, outcome = ("done", "adopted" if it["kind"] == "todo" else "bypassed") if how == "done" else ("dropped", "rejected")
    c = all_cards.get(it["card"] or "")
    if outcome == "adopted" and c is not None and getattr(c, "tools", None):
        # 能让它办的技能（Q40）：写操作只有经"照这个办"执行成功才算采纳；本人点"办完了"只有纯查询查好了才算
        r = con.execute("select status, plan from runs where item_id=? order by id desc limit 1", (item_id,)).fetchone()
        if not (r and r["status"] == "ready" and (r["plan"] or "[]") == "[]"):
            outcome = "bypassed"
    elif outcome == "adopted" and _plan_not_done(con, item_id):   # 它没办成、本人自己办的：不算它的功劳
        outcome = "bypassed"
    # 按状态条件更新：读完之后别处（网页、自动流程）可能已经把它处理掉了
    if not con.execute("update items set status=?, updated_at=?, card_by_me=0 where id=? and status in ('open','unknown')",
                       (new, now, item_id)).rowcount:
        con.rollback()
        return {"ok": False, "error": "这条已经处理过了"}
    it = store.get_item(con, item_id)          # 更新成功后重读，反馈记最新的标题和内容
    before = after = ""
    if outcome == "adopted" and it["orig_title"]:   # 编辑过的待办：记原值和改后的值，技能会被降级
        outcome = "edited"
        before = f"{it['orig_title']}\n{it['orig_action'] or ''}"
        after = f"{it['title']}\n{it['action'] or ''}"
    feedback.record(con, it, outcome, reason=reason, before=before, after=after, now=now)
    feedback.apply(con, all_cards, it, outcome)
    con.commit()
    if cfg is not None and it["kind"] == "todo" and item_id.startswith("m-"):   # 跟进办完（或不跟了）：在办事项也关掉
        status = "done" if how == "done" or reason == "已经办了" else "dropped"
        try:
            memory_mod.set_commitment_status(cfg, item_id[2:], status)
        except Exception as e:  # noqa: BLE001  记忆写不上不影响这条待办已经办完；下一轮 follow_ups 会补
            print(f"在办事项 {item_id[2:]} 没标上 {status}：{e}", file=sys.stderr)
    return {"ok": True}


def edit_todo(con, item_id, title, action):
    """改待办的标题和内容。只有还开着的待办能改；第一次改之前先把原值存下来。"""
    if not isinstance(title, str) or not isinstance(action, str):
        return {"ok": False, "error": "请求格式不对"}
    title, action = title.strip(), action.strip()
    if not title:
        return {"ok": False, "error": "标题不能为空"}
    if len(title) > 40:
        return {"ok": False, "error": "标题最多 40 个字"}
    if len(action) > 500:
        return {"ok": False, "error": "内容最多 500 个字"}
    # 一条语句里同时判断状态和保存原值，避免和"办完了/不办"并发时改到已关闭的项
    cur = con.execute("update items set orig_title=coalesce(orig_title, title), orig_action=coalesce(orig_action, action), "
                      "title=?, action=?, updated_at=? where id=? and kind='todo' and status='open'",
                      (title, action, int(time.time()), item_id))
    con.commit()
    if cur.rowcount:
        return {"ok": True}
    it = store.get_item(con, item_id)
    if not it:
        return {"ok": False, "error": "找不到这条"}
    return {"ok": False, "error": "这条已经处理过了" if it["kind"] == "todo" else "只有待办能编辑"}


def reopen(con, item_id):
    """结果没确认的项：本人确认没发出去后，退回待确认，可以再发。关掉的待办（自动的、本人关的）都能退回来；到期的跟进除外，它跟着「等别人」走。"""
    now = int(time.time())
    if con.execute("update items set status='open', ai_done=0, closed_why='', reopened_at=?, updated_at=? "
                   "where id=? and kind='todo' and status in ('done','dropped') and archived=0 and (closed_why!='' or id not like 'm-%')",
                   (now, now, item_id)).rowcount:
        # 关的时候记的「原样采纳」作废：再关一次会重新记，不然算两回
        con.execute("delete from feedback where id=(select max(id) from feedback where item_id=?) "
                    "and outcome in ('adopted','bypassed') and distilled=0", (item_id,))
        con.commit()
        return {"ok": True}
    if con.execute("update items set status='open', closed_why='', updated_at=? where id=? and kind='reply' and status='dropped' "
                   "and archived=0 and closed_why like '按规则没理%'", (now, item_id)).rowcount:
        con.commit()
        return {"ok": True}
    cur = con.execute("update items set status='open', draft=coalesce(sent_text, draft), "
                      "ask='上次结果没确认，确认没发出去再发', send_status=null, updated_at=? "
                      "where id=? and status='unknown'", (int(time.time()), item_id))
    if cur.rowcount:
        con.execute("update auto_log set status='undelivered' where item_id=? and status='unknown'", (item_id,))
    con.commit()
    if cur.rowcount:
        return {"ok": True}
    if not store.get_item(con, item_id):
        return {"ok": False, "error": "找不到这条"}
    return {"ok": False, "error": "这条不用重发"}


def set_card_auto(con, cfg, all_cards, name, on):
    """技能页「让它自己做 / 收回」、草稿上的「以后这类直接办」：权限规则里加上或去掉 Start(技能)。"""
    if name not in all_cards:
        return {"ok": False, "error": "没有这个技能"}
    if not isinstance(on, bool):
        return {"ok": False, "error": "请求格式不对"}
    perms.set_start(cfg, name, on)
    store.meta_set(con, f"level_changed:{name}", int(time.time()))
    con.commit()
    return {"ok": True, "auto": on}


def set_item_card(con, all_cards, item_id, card):
    """把还没处理完的活改挂到另一个技能（空串 = 未分类）。之后这件活的反馈算到新技能上。"""
    if not isinstance(card, str):
        return {"ok": False, "error": "请求格式不对"}
    if card and card not in all_cards:
        return {"ok": False, "error": "没有这个技能"}
    cur = con.execute("update items set card=?, hint=case when ?='' then hint else '' end, card_by_me=1, updated_at=? "
                      "where id=? and status='open'", (card, card, int(time.time()), item_id))
    con.commit()
    if cur.rowcount:
        return {"ok": True}
    it = store.get_item(con, item_id)
    if not it:
        return {"ok": False, "error": "找不到这条"}
    if it["status"] == "unknown":
        return {"ok": False, "error": "结果还没确认，先确认再改"}
    return {"ok": False, "error": "这条已经处理过了"}


def merge(con, item_id, into, now=None):
    """把一件事并进另一件：两件都得是开着的待办，都没在办。能用 split 拆回来。"""
    a, b = store.get_item(con, item_id), store.get_item(con, into)
    if not a or not b:
        return {"ok": False, "error": "找不到这条"}
    if item_id == into or a["kind"] != "todo" or b["kind"] != "todo":
        return {"ok": False, "error": "这两条合不了"}
    if b["status"] != "open":
        return {"ok": False, "error": "要并进去的那件已经处理过了"}
    if (con.execute("select 1 from runs where item_id=? and status in ('want','preparing','queued','running')",
                    (item_id,)).fetchone()
            or con.execute("select 1 from talks where item_id=? and status='running'", (item_id,)).fetchone()):
        return {"ok": False, "error": "这件正在办，先等它办完"}
    now = int(now or time.time())
    if not con.execute("delete from items where id=? and status='open'", (item_id,)).rowcount:
        con.rollback()
        return {"ok": False, "error": "这条已经处理过了"}
    store.add_part(con, into, a, now)   # 并进去：这件事成了那件事的一段（会话绑定），能拆回来
    con.execute("update item_parts set item_id=? where item_id=?", (into, item_id))
    con.execute("update items set last_msg_time=max(coalesce(last_msg_time,0),?), updated_at=?, "
                "link=case when coalesce(link,'')='' then ? else link end where id=?",
                (a["last_msg_time"] or 0, now, a["link"] or "", into))
    con.commit()
    return {"ok": True}


def split(con, item_id, now=None):
    """并进来的一段拆回成单独的事（本人在页面上点「拆出去」）。"""
    p = con.execute("select * from item_parts where id=?", (item_id,)).fetchone()
    if p is None:
        return {"ok": False, "error": "找不到这条" if store.get_item(con, item_id) is None else "这条没有并到别的事里"}
    now = int(now or time.time())
    con.execute("""insert or ignore into items(id,kind,source,conv,channel,card,hint,title,place,action,status,
                     created_at,updated_at,last_msg_time,msg_keys,people) values(?,?,?,?,?,?,?,?,?,?,'open',?,?,?,?,?)""",
                (p["id"], p["kind"] or "todo", p["source"], p["conv"], p["channel"], p["card"], p["hint"], p["title"],
                 p["place"], p["action"], p["created_at"] or now, now, p["last_msg_time"], p["msg_keys"], p["people"]))
    con.execute("delete from item_parts where id=?", (item_id,))
    con.commit()
    return {"ok": True}
