"""核对本次审批。能唯一匹配的同意邮件直接开办，其余交给常规分拣。"""
import json
import re
from email.utils import getaddresses

from . import inbox, mail_settings, perms, settings, store
from .connectors.mail import addrs_of, key_of, mailbox_prefix

# 旧事项的 ask 是自然语言。只识别审批等待，其他需要本人确认的条件不能一起消掉。
WAIT = re.compile(r"还没批|尚未批|未获批|待审批|(?:等|待)[^。；，\n]{0,48}(?:批准|审批|同意|批复)")
OTHER = re.compile(r"本人|核实|确认|复核后|另需|还需|还要|还得|以及|和|与|双方|两边|共同|、|不同意|拒绝|驳回|未通过|没通过")
AGREED = re.compile(r"(?:同意|批准|审批通过|同意开通|同意申请|同意办理|已批准|通过)[。.!！]*")


def waiting(text):
    return bool(text and WAIT.search(text) and not OTHER.search(text))


def parent_key(row):
    """room_id 最后一项是本信，倒数第二项才是最近的上游，不能拿整串历史匹配。"""
    refs = (row["room_id"] or "").split()
    try:
        prefix = mailbox_prefix(row["conv"])
    except (IndexError, KeyError):  # 只有 room_id 的旧记录归原邮箱
        prefix = "m:"
    return key_of(refs[-2], prefix) if len(refs) >= 2 else ""


def evidence_keys(con, item):
    evidence = set()
    for row in [item, *store.parts(con, item["id"])]:
        try:
            keys = json.loads(row["msg_keys"] or "[]")
        except ValueError:
            continue
        if isinstance(keys, list):
            evidence.update(k for k in keys if isinstance(k, str))
    return evidence


def _approver(request, ask, sender):
    # 只用原申请里的收件人姓名和地址，不信回信自报的姓名。
    recipients = addrs_of(request)
    names = getaddresses(recipients["to"] + recipients["cc"])
    clause = re.split(r"[。；\n]", ask, 1)[0]
    matches = {addr.lower() for name, addr in names if addr and (
        addr.lower() in clause.lower() or (len(name) >= 2 and name in clause))}
    if matches != {sender}:
        return ""
    return next((name or sender for name, addr in names if addr.lower() == sender), "")


def _unconditional(body, name):
    lines = body.splitlines()
    if not lines or not AGREED.fullmatch(lines[0].strip()):
        return False
    rest = "\n".join(lines[1:]).strip()
    # 允许签名里的姓名、部门和分隔线下的公司信息，不能仅凭第一行忽略附加条件。
    signature = re.split(r"(?m)^-{2,}\s*$", rest, maxsplit=1)[0].strip()
    return not signature or bool(re.fullmatch(re.escape(name) + r"(?:[ \t]+[\w ]{1,24}(?:部|中心|组))?", signature))


def verified_mail(con, cfg, item, rows, new_keys, keys):
    """模型引用的新回信必须明确同意，回复的是本事项的申请，且来自该申请指名的审批人。"""
    replies = [r for r in rows if r["key"] in new_keys and r["key"] in keys and r["inbound"]]
    if len(replies) != 1 or not waiting(item["ask"]):
        return False
    target = _target(con, cfg, replies[0])
    return bool(target and target["id"] == item["id"])


def _matches_mail(con, item, reply, parent):
    body = (reply["content"] or "").partition("\n\n")[2].strip()
    request = con.execute("select * from messages where key=? and source='mail'", (parent,)).fetchone()
    if not request or request["msg_time"] >= reply["msg_time"]:
        return False
    name = _approver(request, item["ask"], reply["sender_no"])
    return bool(name and _unconditional(body, name))


def _target(con, cfg, reply):
    if mailbox_prefix(reply["conv"]) != "m:":  # 私人邮箱不接受公司审批，即使发件地址属于公司
        return None
    mail = mail_settings.load(cfg)
    domain = mail["address"].rpartition("@")[2]
    if not mail["enabled"] or not domain or (reply["sender_no"] or "").rpartition("@")[2] != domain:
        return None
    if con.execute("select 1 from messages where conv=? and key!=? and msg_time>=?",
                   (reply["conv"], reply["key"], reply["msg_time"])).fetchone():
        return None
    parent = parent_key(reply)
    if not parent:
        return None
    rows = con.execute("select * from items where conv=? and kind='todo' and source='mail' "
                       "and status='open' and coalesce(archived,0)=0", (reply["conv"],)).fetchall()
    owners = [it for it in rows if parent in evidence_keys(con, it)]
    if len(owners) != 1:
        return None
    it = owners[0]
    if not waiting(it["ask"]) or not _matches_mail(con, it, reply, parent):
        return None
    if con.execute("select 1 from talks where item_id=?", (it["id"],)).fetchone():
        return None
    if con.execute("select 1 from events where key=?", ("auto-go:" + it["id"],)).fetchone():
        return None
    return it


def route(con, cfg, now):
    """精确引用优先于同主题转发。开办、合并证据和消费邮件由拉取端一起提交。"""
    if settings.go_block(cfg):
        return []
    pending = con.execute(
        "select m.* from messages m where m.source='mail' and m.inbound=1 and m.processed=0 "
        "and not exists(select 1 from messages n where n.conv=m.conv and n.key!=m.key "
        "and (n.processed=0 or n.msg_time>=m.msg_time))").fetchall()
    started = []
    for reply in pending:
        item = _target(con, cfg, reply)
        if not item or not item["card"] or not perms.started(cfg, item["card"]):
            continue
        keys = json.loads(item["msg_keys"] or "[]")
        if not isinstance(keys, list) or reply["key"] in keys:
            continue
        note = f"系统自动识别到本次申请的审批同意邮件（信{reply['key'][:6]}），核对原申请和回信后去办。"
        if not inbox.start_item(con, item["id"], note, now, context=note):
            continue
        store.update_item(con, item["id"], ask="", msg_keys=json.dumps([*keys, reply["key"]]),
                          updated_at=now, last_msg_time=reply["msg_time"])
        con.execute("update messages set processed=1 where key=?", (reply["key"],))
        started.append(item["id"])
    return started
