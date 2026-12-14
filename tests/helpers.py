from core import store
from core.connectors.base import RISK_INTERNAL, Connector

CARD_BODY = "## 什么情况算这类活\n同事问系统怎么用\n\n## 规则\n- 先给入口再给步骤\n"


def add_card(cfg, name, title="", level=0, body=CARD_BODY):
    """level：1 = 放了权（权限规则里加 Start(技能)），0 = 没放。"""
    from core import perms
    p = cfg.cards_dir / f"{name}.md"
    p.write_text(f"---\nname: {name}\ntitle: {title or name}\nactions: [wecom.send_text]\n---\n{body}", encoding="utf-8")
    perms.set_start(cfg, name, bool(level))
    return p


def add_msg(con, conv="p:internal_direct:张三", sender="张三", content="这个页面怎么用？", t=1000,
            inbound=1, channel="internal_direct", at_me=0, sender_no=None, key=None, msg_type="text"):
    store.insert_message(con, {
        "key": key or f"{conv}|{t}|{content}", "source": "wecom", "channel": channel, "conv": conv,
        "room_id": None, "sender": sender, "sender_no": sender_no, "receiver": None, "msg_time": t,
        "msg_type": msg_type, "content": content, "inbound": inbound, "at_me": at_me})
    con.commit()


class FakeConn(Connector):
    name = "wecom"
    actions = ("send_text",)
    notes = "测试来源注意事项"

    def __init__(self, risk=RISK_INTERNAL, ok=True):
        self.sent = []
        self._risk = risk
        self._ok = ok

    def relevant(self, row):
        return row["channel"].endswith("direct") or bool(row["at_me"])

    def direct(self, channel):
        return channel.endswith("direct")

    def label(self, conv, channel, rows):
        return conv.split(":")[-1], "私聊"

    def reply_to(self, conv, channel, title):
        return title if channel == "internal_direct" else ""

    def risk(self, action, item):
        return self._risk

    def act(self, action, con, item, text):
        self.sent.append(text)
        if not self._ok:
            return {"ok": False, "error": "发送没成功：测试"}
        return {"ok": True, "ext_id": f"m{len(self.sent)}", "status": "queued"}


def fake_llm(result):
    calls = []

    def f(prompt, system, schema, **kw):
        calls.append({"prompt": prompt, "system": system, "schema": schema, "kw": kw})
        if isinstance(result, Exception):
            raise result
        return result

    f.calls = calls
    return f


def add_team_card(team_dir, name, title="", level=0, body=CARD_BODY):
    p = team_dir / f"{name}.md"
    p.write_text(f"---\nname: {name}\ntitle: {title or name}\nactions: [wecom.send_text]\n---\n{body}", encoding="utf-8")
    return p
