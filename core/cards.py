"""技能：一类活一个 Markdown 文件。头信息写 name/title/actions，正文写什么情况算、怎么做、规则、例子。
放没放权不写在技能里，是权限规则里的 Start(技能)（core/perms.py）。"""
import fcntl
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import toolspec

FM = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.S)
SUMMARY_LIMIT = 1500
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,39}")
LOCK_NAME = ".cards.lock"


class CardError(ValueError):
    """给本人看的改技能错误：文案里不带路径。"""


@contextmanager
def _locked(cards_dir):
    """同一个工作目录下改技能串行进行：网页进程和拉取进程可能同时改同一个技能。"""
    d = Path(cards_dir)
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / LOCK_NAME, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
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


def _split(path):
    m = FM.match(path.read_text(encoding="utf-8").replace("\r\n", "\n"))
    if not m:
        raise ValueError(f"{path}：开头缺少 --- 包起来的头信息")
    return m.group(1), m.group(2)


def _one_line(s):
    return " ".join(str(s or "").split())


def _no_heading(s):
    """开头的 # 换成全角，免得正文里冒出新的小节。"""
    s = _one_line(s)
    n = len(s) - len(s.lstrip("#"))
    return "＃" * n + s[n:]


@dataclass
class Card:
    name: str
    title: str
    actions: list = field(default_factory=list)
    body: str = ""
    path: Path | None = None
    team: bool = False      # 来自仓库 shared/cards 的团队技能：只读，改之前先 adopt 成个人技能
    tools: list = field(default_factory=list)    # [(模板, 风险)]，见 toolspec；空 = 不能"让它去办"
    hints: list = field(default_factory=list)    # 未分类事项的 hint 等于其中一项时直接挂到这个技能
    prepare: str = "auto"                        # auto：事项进来就准备；manual：点了"让它去办"才准备
    mode: str = "headless"                       # headless：后台带工具办；session：开 Claude Code 会话本人看着办

    def section(self, heading):
        m = re.search(rf"^##\s*{re.escape(heading)}\s*\n(.*?)(?=^##\s|\Z)", self.body, re.S | re.M)
        return m.group(1).strip() if m else ""


def parse(text, path=None):
    text = text.replace("\r\n", "\n")
    m = FM.match(text)
    where = path or "技能"
    if not m:
        raise ValueError(f"{where}：开头缺少 --- 包起来的头信息")
    meta = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.split(" #", 1)[0].strip()
        if v.startswith("[") and v.endswith("]"):
            v = [x.strip() for x in v[1:-1].split(",") if x.strip()]
        meta[k.strip()] = v
    if not meta.get("name"):
        raise ValueError(f"{where}：缺少 name")
    acts = meta.get("actions", [])

    def as_list(key):
        v = meta.get(key, [])
        return v if isinstance(v, list) else ([v] if v else [])

    try:
        tools = toolspec.parse_tools(as_list("tools"))
    except ValueError as e:
        raise ValueError(f"{where}：{e}")
    prepare = meta.get("prepare") or "auto"
    if prepare not in ("auto", "manual"):
        raise ValueError(f"{where}：prepare 只能是 auto 或 manual")
    mode = meta.get("mode") or "headless"
    if mode not in ("headless", "session"):
        raise ValueError(f"{where}：mode 只能是 headless 或 session")
    return Card(name=meta["name"], title=meta.get("title") or meta["name"],
                actions=acts if isinstance(acts, list) else [acts], body=m.group(2), path=path,
                tools=tools, hints=as_list("hints"), prepare=prepare, mode=mode)


def load_all(cards_dir):
    d = Path(cards_dir)
    out = {}
    for p in sorted(d.glob("*.md")) if d.exists() else []:
        c = parse(p.read_text(encoding="utf-8"), p)
        out[c.name] = c
    return out


def load_all_safe(cards_dir):
    """坏技能跳过，不让一个技能写错拖垮整轮。返回 (技能, 错误提示列表)。"""
    d = Path(cards_dir)
    out, errors = {}, []
    for p in sorted(d.glob("*.md")) if d.exists() else []:
        try:
            c = parse(p.read_text(encoding="utf-8"), p)
        except (ValueError, OSError) as e:
            reason = str(e)
            if reason.startswith(f"{p}："):
                reason = reason[len(str(p)) + 1:]
            errors.append(f"技能 {p.name} 写错了：{reason}")
            continue
        out[c.name] = c
    return out, errors


def load_for(cfg):
    """个人技能 + 团队技能。个人有的用个人的；个人没有、团队有的标 team=True。返回 (技能, 错误提示列表)。"""
    from . import config as config_mod
    out, errors = load_all_safe(cfg.cards_dir)
    if cfg.extra.get("team", {}).get("enabled", True):
        team, terr = load_all_safe(Path(config_mod.SHARED) / "cards")
        errors += [f"团队{e}" for e in terr]
        for name, c in team.items():
            if name not in out:
                c.team = True
                out[name] = c
    return out, errors


def strip_level(path):
    """去掉旧技能头信息里的 level 行（放权已搬进权限规则）。返回改没改。"""
    with _locked(path.parent):
        fm, body = _split(path)
        new = "\n".join(x for x in fm.splitlines() if not re.match(r"^level\s*:", x))
        if new == fm:
            return False
        _replace(path, f"---\n{new}\n---\n{body}")
        return True


def card_section_lines(body):
    m = re.search(r"^##\s*规则\s*\n(.*?)(?=^##\s|\Z)", body, re.S | re.M)
    return [x.strip() for x in m.group(1).splitlines()] if m else []


def append_rule(card, rule):
    """在「## 规则」这一节末尾加一条；没有这一节就在正文末尾新建一节。"""
    line = f"- {_one_line(rule)}"
    with _locked(card.path.parent):
        fm, body = _split(card.path)
        if line in card_section_lines(body):
            card.body = body
            return
        sec = re.search(r"^##\s*规则\s*\n(.*?)(?=^##\s|\Z)", body, re.S | re.M)
        if sec:
            content = sec.group(1).rstrip("\n")
            new_sec = (content + "\n" if content.strip() else "") + line + "\n\n"
            body = body[:sec.start(1)] + new_sec + body[sec.end(1):].lstrip("\n")
        else:
            body = body.rstrip("\n") + ("\n\n" if body.strip() else "") + "## 规则\n" + line + "\n"
        _replace(card.path, f"---\n{fm}\n---\n{body}")
    card.body = body


def create_card(cards_dir, name, title, when, how, rules, examples, steps=False):
    """新建一个技能，放权等级 0。名字只能用小写字母、数字和 -。steps：怎么做按行保留，一行一步。"""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise CardError("技能名只能用小写字母、数字和 -，2 到 40 个字符")
    d = Path(cards_dir)
    title = _one_line(title).replace("#", "＃")[:20] or name
    if title.startswith("[") and title.endswith("]"):
        title = "【" + title[1:-1] + "】"
    how = "\n".join(_no_heading(x) for x in how.splitlines() if x.strip()) if steps else _no_heading(how)
    body = (f"## 什么情况算这类活\n{_no_heading(when)}\n\n## 怎么做\n{how}\n\n## 规则\n"
            + "".join(f"- {_one_line(r)}\n" for r in rules if _one_line(r))
            + "\n## 例子\n" + "".join(f"- {_one_line(e)}\n" for e in examples if _one_line(e)))
    with _locked(d):
        p = d / f"{name}.md"
        if p.exists() or name in load_all_safe(d)[0]:
            raise CardError(f"已经有一个叫 {name} 的技能")
        _replace(p, f"---\nname: {name}\ntitle: {title}\nactions: []\n---\n{body}")
    return parse(p.read_text(encoding="utf-8"), p)


def prompt_summary(cards):
    if not cards:
        return "（还没有技能，所有活都先归为未分类）"
    return "\n\n".join(f"### {c.name}（{c.title}）\n{c.body.strip()[:SUMMARY_LIMIT]}" for c in cards.values())
