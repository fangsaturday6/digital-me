"""分拣写库：新分拣 run（core/sort.py）建事、并事、存回复草稿、拼对话行、取图片时用的公用函数。
（常驻化第 6 阶段从旧的 triage.py 里留下来的部分；判断都在 run 里，这里只管照模型的决定写库、校验编号。）"""
import hashlib
import json
import re
import time

from . import feedback, media, store
from .mask import mask


def fmt_time(t):
    return time.strftime("%m-%d %H:%M", time.localtime(t))


def pick_card(all_cards, name, hint):
    name = (name or "").strip()
    if name in all_cards:
        return name, ""
    return "", ((hint or "").strip() or name)[:20]


def upsert_reply(con, rid, conn, conv, channel, title, place, to_name, draft, ask, card, hint, now, last_time):
    con.execute("""insert into items(id,kind,source,conv,channel,card,hint,title,place,to_name,draft,ask,status,
                     auto,created_at,updated_at,last_msg_time)
        values(?,'reply',?,?,?,?,?,?,?,?,?,?,'open',0,?,?,?)
        on conflict(id) do update set draft=excluded.draft, ask=excluded.ask,
          card=case when items.card_by_me=1 and items.status in ('open','unknown') then items.card else excluded.card end,
          hint=case when items.card_by_me=1 and items.status in ('open','unknown') then items.hint else excluded.hint end,
          card_by_me=case when items.card_by_me=1 and items.status in ('open','unknown') then 1 else 0 end,
          status='open', auto=0, send_status=null, title=excluded.title, place=excluded.place, to_name=excluded.to_name,
          updated_at=excluded.updated_at, last_msg_time=excluded.last_msg_time""",
                (rid, conn.name, conv, channel, card, hint, title, place, to_name, draft, ask, now, now, last_time))


def archive_auto(con, rid, existing):
    """自动发出的项被新消息重开前，旧行改名存档，"做错了"还能按到它。"""
    if existing and existing["auto"] == 1 and existing["status"] in ("sent", "unknown"):
        archived = f"{rid}-a{existing['last_msg_time']}"
        con.execute("update items set id=?, archived=1, card_by_me=0 where id=?", (archived, rid))
        con.execute("update auto_log set item_id=? where id=(select id from auto_log where item_id=? "
                    "and status in ('sent','unknown','undelivered') and (ext_id=? or status='unknown') "
                    "order by at desc, id desc limit 1)", (archived, rid, existing["ext_id"] or ""))
        return True
    return False


def close_answered(con, rid, now):
    it = store.get_item(con, rid)
    if it and it["status"] == "open":
        store.update_item(con, rid, status="answered", updated_at=now, card_by_me=0)
        feedback.record(con, it, "bypassed", now=now)


MAX_IMAGES = 4


MAX_IMAGE_BYTES = 5_000_000


FAIL_TTL = 1800


def _fetch(con, cfg, url, http, now):
    """下载一张图。失败记 30 分钟负缓存（meta），期间不再重试；只在地址在白名单内时才记。"""
    if not url or not media.allowed(cfg, url):
        return None
    have = media.local_name(cfg, url)
    if have:
        return media.media_dir(cfg) / have
    key = "media_fail:" + media.stem(url)
    ts = store.meta_get(con, key)
    if ts and now - int(ts) < FAIL_TTL:
        return None
    p = media.fetch_image(cfg, url, http=http)
    if p is None:
        store.meta_set(con, key, now)
        con.commit()
    return p


def pick_images(con, cfg, ctx, http, now):
    """下载这段对话里的图片，最多带最近 4 张，单张超过 5MB 的跳过。返回 ({消息 key: 第几张}, [路径], {消息 key: 没附上的说法})。"""
    got = []
    notes = {}
    for m in ctx:
        if m["msg_type"] != "image":
            continue
        p = _fetch(con, cfg, media.media_url(m["content"]), http, now)
        if p and p.stat().st_size <= MAX_IMAGE_BYTES:
            got.append((m["key"], p))
        else:
            notes[m["key"]] = "[图片，没下载到]"
    for key, _ in got[:-MAX_IMAGES]:
        notes[key] = "[图片，未附上]"
    got = got[-MAX_IMAGES:]
    return {k: n for n, (k, _) in enumerate(got, 1)}, [p for _, p in got], notes


def _get(m, k):
    try:
        return m[k]
    except (IndexError, KeyError):
        return None


def line(cfg, m, nos, notes, no=0, group=False, quote=False):
    who = f"{no}. " if no else ""
    who += "【@我】" if group and m["at_me"] else ""
    who += f"[{fmt_time(m['msg_time'])}] {m['sender']}{'（我）' if not m['inbound'] else ''}: "
    t = m["msg_type"]
    if t == "text":
        text = m["content"] + (f"\n（引用的往来：\n{m['quoted']}\n）" if quote and _get(m, "quoted") else "")
        return who + mask(text, cfg.mask_extra)
    if t == "image":
        return who + (f"[图片 第{nos[m['key']]}张]" if m["key"] in nos else notes[m["key"]])
    if t == "file":
        return who + f"[文件 {media.file_name(m['content'])}]"
    return who + f"[{t}]"


LINK_RE = re.compile(r"https?://[^\s<>\"'\u3000-\u303f\uff01-\uff5e]+")


def todo_link(link, ctx):
    """模型给的网址必须原样出现在这段对话的消息里，只认 http(s)；对不上就不要。"""
    if not isinstance(link, str) or not LINK_RE.fullmatch(link.strip()):
        return ""
    link = link.strip()
    for m in ctx:
        if m["msg_type"] == "text" and link in LINK_RE.findall(m["content"] or ""):
            return link
    return ""


def evidence(nums, ctx):
    """模型给的消息编号 → 这几条消息的 key（按时间顺序，编号对不上的丢掉）。"""
    nums = {n for n in (nums if isinstance(nums, list) else []) if isinstance(n, int) and not isinstance(n, bool)}
    return [m["key"] for i, m in enumerate(ctx, 1) if i in nums]


def merge_target(con, conv, same_as, elsewhere=()):
    """模型说是同一件事的那条待办：必须是这个会话里还开着的，或者是给模型看过的「同一个人别处的事」「在等这个人批的事」。"""
    if not isinstance(same_as, str) or not same_as.strip():
        return None
    r = con.execute("select * from items where id=? and kind='todo' and status='open'", (same_as.strip(),)).fetchone()
    return r if r is not None and (r["conv"] == conv or r["id"] in elsewhere) else None


def busy(con, item_id):
    """正在办的，不能被新消息改写内容。"""
    return con.execute("select 1 from talks where item_id=? and status='running'", (item_id,)).fetchone()


def save_todo(con, conn, conv, channel, title, place, t, card, hint, link, keys, now, last_time, mem=(), skip="", elsewhere=()):
    """新的事：建一条；按本人的要求不列的，建成已关掉的，留着理由，能退回。是已有的事：新的一条记成并入（能拆开），主条换成合起来的说法。"""
    main = merge_target(con, conv, t.get("same_as"), elsewhere)
    tid = "t-" + hashlib.sha1(f"{conv}|{t['title']}".encode()).hexdigest()[:10]
    if main is not None and main["id"] == tid:
        pass   # 标题没变，只更新主条
    elif main is not None:   # 是已有的事：这一段记进它的 item_parts（会话绑定，能拆开）
        tid = "t-" + hashlib.sha1(f"{conv}|{t['title']}|{main['id']}|{last_time}".encode()).hexdigest()[:10]
        store.add_part(con, main["id"], {"id": tid, "kind": "todo", "source": conn.name, "conv": conv, "channel": channel,
                                         "card": card, "hint": hint, "title": t["title"],
                                         "place": f"来自 {title} · {place.split(' ')[0]}", "action": t["action"],
                                         "msg_keys": json.dumps(keys), "last_msg_time": last_time, "created_at": now,
                                         "people": people_of(t)}, now)
    else:
        con.execute("""insert or ignore into items(id,kind,source,conv,channel,card,hint,title,place,action,ask,
                         status,created_at,updated_at,last_msg_time,link,msg_keys,mem,closed_why,people)
            values(?,'todo',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (tid, conn.name, conv, channel, card, hint, t["title"], f"来自 {title} · {place.split(' ')[0]}",
                     t["action"], t.get("ask", ""), "dropped" if skip else "open", now, now, last_time, link,
                     json.dumps(keys), json.dumps(list(mem)), f"按你的要求没列：{skip}" if skip else "", people_of(t)))
    if main is None:
        return
    fields = {"last_msg_time": last_time, "updated_at": now}
    if main["id"] == tid:
        try:
            old = json.loads(main["msg_keys"] or "[]")
        except ValueError:
            old = []
        fields["msg_keys"] = json.dumps(old + [k for k in keys if k not in old])
    if not busy(con, main["id"]):   # 本人改过的文字不动
        if not main["orig_title"] and not main["orig_action"]:
            fields.update(title=t["title"], action=t["action"])
        if t.get("ask") and not main["ask"]:
            fields["ask"] = t["ask"]
        elif t.get("replace_ask") and main["ask"] == t["replace_ask"]:   # 仅替换已核对的原审批提醒
            fields["ask"] = t["ask"]
        if link and not main["link"]:
            fields["link"] = link
        if mem:
            fields["mem"] = json.dumps(list(mem))
    if people_of(t):   # 并进来的那边可能看清了谁申请、谁审批
        fields["people"] = people_of(t)
    store.update_item(con, main["id"], **fields)


def people_of(t):
    return str(t.get("people") or "").strip()[:300]

