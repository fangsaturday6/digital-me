"""外部会话按企微存档 ID 回原会话。显示名只作展示，不作发送目标。"""
import re

CHANNELS = ("external_direct", "external_group")
CONTACT = re.compile(r"w[mo][A-Za-z0-9_-]{30}")
ROOM = re.compile(r"wr[A-Za-z0-9_-]{30}")


def enabled(cfg):
    return cfg.wecom.get("external_auto_reply") is True


def person(msg, directory):
    """私聊 #60 的 from 是昵称、from_openid 是账号。群 #62 的 from 本身就是账号。"""
    group = msg["channel"] == "external_group"
    uid = msg["sender_no"] or (msg["sender"] if group else "")
    if not uid:
        return None
    if CONTACT.fullmatch(uid):
        return {"no": "external:" + uid, "name": msg["sender"] or "外部联系人", "depts": ["外部联系人"]}
    if not group:
        return None
    # 群里也有同事，按账号匹配，不用昵称猜工号。
    staff = directory.find(uid, "")
    if staff:
        return staff
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid):
        return {"no": "group-member:" + uid, "name": msg["sender"] or uid, "depts": ["群成员，部门未知"]}
    return None


def target(con, conv, channel):
    if channel == "external_group" and conv.startswith("g:") and ROOM.fullmatch(conv[2:]):
        return {"chat_id": conv[2:], "recipient_type": "group"}
    if channel != "external_direct" or not conv.startswith("p:external_direct:"):
        return None
    # 存档按昵称归并私聊，遇到同名或缺 ID 不能猜是哪一个。发送前再次核对。
    ids = con.execute("select distinct sender_no from messages where source='wecom' and channel=? "
                      "and conv=? and inbound=1 limit 2", (channel, conv)).fetchall()
    if len(ids) == 1 and CONTACT.fullmatch(ids[0][0] or ""):
        return {"external_userid": ids[0][0], "recipient_type": "person"}
    return None
