"""会议：只读会议数字人的 Markdown 存档，把每场会的逐句对话变成消息，不看纪要。私密会议一律不读。

整理稿（改过错字、去过口头禅的对话）只给人看：找待办、引原话用的都是逐句对话。"""
import hashlib
import re
import time
from datetime import datetime
from pathlib import Path

from .. import meetings as meetings_mod
from ..mask import mask
from .. import store
from .base import Connector

WINDOW = 7 * 86400      # 近 7 天的会自动找待办，更早的只入库，本人点了再找
SETTLE = 900            # 散会后还会核对说话人、重听碎句，文件这么久没动才算定稿
LINE_RE = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\] ([^：]{1,40})：(.*)$")


def _clean(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1].strip()
    return v


def parse(text, section="对话"):
    """返回 (frontmatter 字典, 「对话」（或指定的那一节）的各行)。没有 frontmatter 返回 (None, [])。"""
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return None, []
    fm, i = {}, 1
    while i < len(lines) and lines[i].strip() != "---":
        k, sep, v = lines[i].partition(":")
        if sep and k.strip():
            fm[k.strip().lower()] = _clean(v)
        i += 1
    if i >= len(lines):
        return None, []
    out, inside, body = [], False, False
    for line in lines[i + 1:]:
        if re.match(r"^##(?!#)", line):
            name = line.lstrip("#").strip()
            inside = name == section and not body      # 对话后面的任务结果里也可能有同名的标题
            body = body or name == "对话"
        elif inside and line.strip():
            out.append(line.strip())
    return fm, out


def _time(v):
    try:
        return int(datetime.fromisoformat(v.strip()).timestamp())
    except (ValueError, AttributeError):
        return None


def utterances(lines, started):
    """[(时间, 说话人, 话)]，按时间排。没有时刻的行接在上一句后面；过了零点的算第二天。"""
    out = []
    day = datetime.fromtimestamp(started).replace(hour=0, minute=0, second=0)
    for line in lines:
        m = LINE_RE.match(line)
        if m:
            t = int(day.timestamp()) + int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
            if t < started - 43200:
                t += 86400
            out.append([t, m[4].strip(), m[5].strip()])
        elif out:
            out[-1][2] += "\n" + line
    return sorted((x for x in out if x[2]), key=lambda x: x[0])


def polished(folder, mid, said):
    """这场会的整理稿，按 (时间, 说话人) 对到逐句对话上：[整理后的文字]，和 said 一一对应。
    said：库里的 [(时间, 说话人, 话)]。整理稿里去掉了的（只剩口头禅）是空串；
    没有整理稿、私密、文件已经变了和库里对不上时返回 None。"""
    try:
        text = (Path(folder) / f"{mid}.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    fm, lines = parse(text)
    started = _time((fm or {}).get("started", ""))
    if started is None or fm.get("private", "").lower() in ("yes", "true", "1") or utterances(lines, started) != [list(x) for x in said]:
        return None
    left = {}
    for t, who, words in utterances(parse(text, "整理稿")[1], started):
        left.setdefault((t, who), []).append(words)
    if not left:
        return None
    return [left[t, who].pop(0) if left.get((t, who)) else "" for t, who, _ in said]


class Meetings(Connector):
    name = "meetings"
    replies = False
    long = True           # 一场会几百句：整场分段看，不只看最后几句
    actions = ()
    notes = ("这是一场会议的逐句对话，语音识别出来的，有错字和同音字，说话人多半只有\"说话人N\"这样的代号；reply.needed 一律 false，"
             "waiting 和 memory 一律空。只列{me}要做的：标了（我）的人自己答应的；别人点名{names}去做、确认或拍板的；"
             "别人对着（我）说、（我）应下来的。没点名、看不出是谁的活不要列，会上随口一提的想法不要列。"
             "看不准是不是{me}的，列出来但 ask 写清楚哪里没说清。action 写清背景、要做什么、给谁、什么时候要，不懂的词照原话写，别猜。"
             "todos.msgs 必须引到原话。")

    def __init__(self, cfg, http=None):
        self.cfg = cfg
        m = cfg.extra.get("meetings", {})
        self.dir = Path(m.get("dir", "")).expanduser() if m.get("dir") else None
        self.me_names = list(m.get("me_names", []))
        self.notes = self.notes.format(me=cfg.me, names="、".join(dict.fromkeys([cfg.me, *self.me_names])))
        self.facts = ("这是一场会议的逐句对话，语音识别出来的，有错字和同音字，说话人多半只有\"说话人N\"这样的代号，标了（我）的是{me}本人；"
                      "会上有人叫{names}，指的是{me}。会议不用回复。").format(
            me=cfg.me, names="、".join(dict.fromkeys([cfg.me, *self.me_names])))

    def pull(self, con, now, log):
        if not self.dir or not self.dir.is_dir():
            return ["会议目录不在"]
        n = bad = 0
        for p in sorted(self.dir.glob("*.md")):
            try:
                mtime = p.stat().st_mtime_ns
                seen = store.meta_get(con, f"meeting:file:{p.stem}", "")
                if seen.split("|")[0] == str(mtime):
                    continue
                fm, lines = parse(p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as e:
                log(f"会议 {p.name}：读不了（{type(e).__name__}），跳过")
                bad += 1
                continue
            if fm is None:
                continue
            mid = re.sub(r"[^\w-]", "", fm.get("id") or p.stem)
            conv = f"m:{mid}"
            if fm.get("private", "").lower() in ("yes", "true", "1"):   # 私密会议，内容一个字都不留
                con.execute("delete from messages where conv=? and source=?", (conv, self.name))
                store.meta_set(con, f"meeting:file:{p.stem}", f"{mtime}|")
                continue
            started, ended = _time(fm.get("started", "")), _time(fm.get("ended", ""))
            if started is None or ended is None or now - mtime / 1e9 < SETTLE:
                continue
            said = utterances(lines, started)
            sha = hashlib.sha1(repr(said).encode()).hexdigest()
            if sha != seen.partition("|")[2]:
                n += self._save(con, conv, mid, fm.get("title", ""), said, ended >= now - WINDOW)
            store.meta_set(con, f"meeting:title:{mid}", fm.get("title", ""))
            store.meta_set(con, f"meeting:file:{p.stem}", f"{mtime}|{sha}")
        con.commit()
        log(f"会议：新 {n} 场")
        return ["有会议没读到"] if bad else []

    def _save(self, con, conv, mid, title, said, find):
        """整场换掉：会后会重新认说话人、合并碎句，旧的句子对不上了。"""
        con.execute("delete from messages where conv=? and source=?", (conv, self.name))
        store.long_reset(con, conv)
        me, count = store.meta_get(con, f"meeting:me:{mid}", ""), {}
        for t, who, text in said:
            k = hashlib.sha1(f"{t}|{text}".encode()).hexdigest()[:12]
            count[k] = count.get(k, 0) + 1
            mine = bool(me) and who == me
            store.insert_message(con, {
                "key": f"meeting:{mid}:{k}:{count[k]}", "source": self.name, "channel": "meeting", "conv": conv, "room_id": title,
                "sender": self.cfg.me if mine else who, "sender_no": who, "receiver": None, "msg_time": t, "msg_type": "text",
                "content": text, "inbound": 0 if mine else 1, "at_me": 0}, processed=0 if find else 1)
        return 1 if said else 0

    def explain(self, errors):
        if not errors:
            return ""
        if "会议目录不在" in errors:
            return "没找到会议记录目录"
        return "部分会议记录没读到，下一轮补"

    def relevant(self, row):
        return True

    def label(self, conv, channel, rows):
        title = (rows[0]["room_id"] or "") if rows else ""
        name = mask(title, self.cfg.mask_extra) or (time.strftime("%m-%d %H:%M", time.localtime(meetings_mod.start_of(conv[2:], rows)))
                                                    if rows else conv[2:])
        return f"会议：{name.replace(' · ', ' ')}", "会议"
