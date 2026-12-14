"""团队技能：仓库根目录 shared/cards/。发布前自动脱敏（打码、人名换成"某同事"、例子只留 3 条），先预览，本人确认后才写。"""
import hashlib
import re
from pathlib import Path

from . import cards as cards_mod
from . import config as config_mod
from . import memory as memory_mod
from . import store
from .mask import mask

NAME_MAX = 500
EXAMPLES_KEEP = 3
CJK = "一-鿿"
STOP = {"系统", "客服", "助手", "机器人", "管理员", "会议纪要", "采购数字人", "所有人", "全员", "大家", "各位", "待定"}
SPLIT_RE = re.compile(r"[()（）/／、,，\s]+")
NOTE = "替换是按字面做的，可能把'李明珠'这种词也换掉，请看一遍预览"
CHANGED = "内容变了，请重新预览"


class MemoryUnreadable(RuntimeError):
    pass


def team_dir(root=None):
    return (Path(root) / "shared" if root else Path(config_mod.SHARED)) / "cards"


def load_card(cfg, name):
    return cards_mod.load_all_safe(cfg.cards_dir)[0].get(name)


def adopt(cfg, card):
    """团队技能复制成个人技能（等级 0，记 from_team），之后的改动只落在个人技能上。个人已有同名技能就直接用，不覆盖。"""
    if not getattr(card, "team", False):
        return card
    if not cards_mod.NAME_RE.fullmatch(card.name or ""):
        raise cards_mod.CardError("技能名不合法")
    d = Path(cfg.cards_dir)
    dst = d / f"{card.name}.md"
    if dst.resolve().parent != d.resolve():
        raise cards_mod.CardError("技能名不合法")
    with cards_mod._locked(d):
        if not dst.exists():
            fm, body = cards_mod._split(card.path)
            lines = [x for x in fm.splitlines() if not re.match(r"^(level|from_team)\s*:", x)]
            cards_mod._replace(dst, "---\n" + "\n".join(lines + [f"from_team: {card.name}"]) + "\n---\n" + body)
        mine = cards_mod.parse(dst.read_text(encoding="utf-8"), dst)
        if mine.name != card.name:
            raise cards_mod.CardError("个人技能里已有同名文件，名字不一致")
        return mine


def _segments(raw):
    """"张三(Tom)" "钱多多/Qian、孙小美" 按括号、斜杠、顿号拆开，每段单独算名字。"""
    out = set()
    for n in raw:
        for seg in SPLIT_RE.split(str(n or "")):
            seg = seg.strip()
            if not seg or seg in STOP:
                continue
            if re.fullmatch(rf"[{CJK}]{{2,4}}", seg) or re.fullmatch(r"[A-Za-z][A-Za-z'.-]{2,}", seg):
                out.add(seg)
    return out


def _names(cfg, con):
    """本人 + 记忆里的人 + 库里出现过的收发人。记忆读不了就报错，不能当成"没有人名"放过去。"""
    raw = [cfg.me] + [str(x).lstrip("@") for x in (cfg.at_me or ())]      # 群里 @本人 的写法
    raw += list(cfg.extra.get("meetings", {}).get("me_names", []))          # 会议纪要里本人的叫法
    try:
        raw += [m.meta.get("key", "") for m in memory_mod.load_all(cfg).values() if m.type == "person"]
    except Exception as e:  # noqa: BLE001
        raise MemoryUnreadable(str(e)) from e
    if con is not None:
        rows = con.execute("select name from (select sender as name, msg_time from messages union all "
                           "select receiver, msg_time from messages) where name is not null "
                           "group by name order by max(msg_time) desc limit ?", (NAME_MAX,))
        raw += [r[0] for r in rows]
    return sorted(_segments(raw), key=len, reverse=True)     # 长名字先换，免得"王小明"被"小明"拆开


def _pattern(n):
    """中文名按字面全替换（中文里人名几乎总挨着别的汉字，宁多勿漏）；英文名按单词边界，免得误伤普通单词。"""
    if re.fullmatch(r"[A-Za-z'.-]+", n):
        return re.compile(rf"(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])", re.I)
    return re.compile(re.escape(n))


def _keep_examples(body):
    m = re.search(r"^##\s*例子\s*\n(.*?)(?=^##\s|\Z)", body, re.S | re.M)
    if not m:
        return body
    lines = [x for x in m.group(1).splitlines() if x.strip()][:EXAMPLES_KEEP]
    tail = body[m.end(1):]
    return body[:m.start(1)] + "".join(f"{x}\n" for x in lines) + ("\n" if tail.strip() else "") + tail.lstrip("\n")


def _desensitize(cfg, card, con=None):
    """返回 (脱敏后的全文, {名字: 替换次数})。"""
    own = con is None and cfg.db_path.exists()
    con = store.connect(cfg.db_path) if own else con
    try:
        names = _names(cfg, con)
    finally:
        if own:
            con.close()
    fm, body = cards_mod._split(card.path)
    lines = [x for x in fm.splitlines() if not re.match(r"^from_team\s*:", x)]
    lines = [x for x in lines if not re.match(r"^level\s*:", x)]
    fixed = re.compile(r"^(name|tools|hints)\s*:")      # name、工具白名单、hints 不动：人名替换会把命令模板改坏
    keep = [x for x in lines if fixed.match(x)]
    rest = "\n".join(x for x in lines if not fixed.match(x)) + "\n---\n" + _keep_examples(body)
    rest = mask(rest, cfg.mask_extra)
    replaced = {}
    for n in names:
        rest, k = _pattern(n).subn("某同事", rest)
        if k:
            replaced[n] = k
    return "---\n" + "\n".join(keep + [rest]), replaced


def desensitize(cfg, card, con=None):
    return _desensitize(cfg, card, con)[0]


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def publish(cfg, name, yes=False, replace=False, root=None, con=None, expect_hash=None):
    card = load_card(cfg, name)
    if card is None:
        return {"ok": False, "error": "没有这个技能"}
    if not cards_mod.NAME_RE.fullmatch(card.name or ""):
        return {"ok": False, "error": "技能名不合法"}
    try:
        text, replaced = _desensitize(cfg, card, con=con)
    except MemoryUnreadable:
        return {"ok": False, "error": "读不了本人记忆，没法确认人名都换掉了，先别发布"}
    try:
        cards_mod.parse(text)
    except ValueError:
        return {"ok": False, "error": "脱敏后技能写坏了，没发布"}
    if not yes:
        return {"ok": True, "preview": text, "replaced": replaced, "hash": _hash(text), "note": NOTE}
    if expect_hash is not None and expect_hash != _hash(text):
        return {"ok": False, "error": CHANGED}
    d = team_dir(root)
    fresh = not d.exists()
    with cards_mod._locked(d):
        if fresh:
            (d / ".gitignore").write_text(".cards.lock\n", encoding="utf-8")
        dst = d / f"{card.name}.md"
        if dst.resolve().parent != d.resolve():
            return {"ok": False, "error": "技能名不合法"}
        if dst.exists() and not replace:
            return {"ok": False, "error": "团队里已有同名技能，要覆盖加 --replace"}
        cards_mod._replace(dst, text)
    return {"ok": True, "path": f"shared/cards/{card.name}.md"}
