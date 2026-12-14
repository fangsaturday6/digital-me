from core import memory, team
from tests.helpers import add_msg

CARD = """---
name: sys-howto
title: 系统怎么用
level: 2
actions: [wecom.send_text]
from_team: sys-howto
---
## 什么情况算这类活
王小明、李雷问系统怎么用

## 怎么做
先给入口再给步骤，找不到就打 13812345678 问爱丽丝

## 规则
- 不替赵钱孙李做决定

## 例子
- 王小明：报表在哪
- 李雷：怎么导出
- 张伟：权限怎么开
- 韩梅梅：密码忘了
- Tom：hi
"""


def make_card(cfg):
    cfg.cards_dir.mkdir(parents=True, exist_ok=True)
    (cfg.cards_dir / "sys-howto.md").write_text(CARD, encoding="utf-8")


def prep(cfg, con):
    make_card(cfg)
    memory.upsert_person(cfg, "王小明", {"部门": "财务部"}, "s", "2026-11-30")
    add_msg(con, sender="李雷", content="怎么导出")
    add_msg(con, sender="爱丽丝", content="这样", inbound=0, t=2000)
    con.execute("update messages set receiver='韩梅梅' where sender='爱丽丝'")
    add_msg(con, sender="张伟", content="x", t=3000)
    con.commit()


def test_desensitize(cfg, con):
    prep(cfg, con)
    text = team.desensitize(cfg, team.load_card(cfg, "sys-howto"), con=con)
    assert "13812345678" not in text
    for n in ("王小明", "李雷", "爱丽丝", "张伟"):
        assert n not in text
    assert "某同事" in text
    assert "问爱丽丝" not in text and "问某同事" in text      # 紧挨着汉字的名字也要换
    assert "赵钱孙李" in text                 # 不在名单里的词不动
    ex = text.split("## 例子\n", 1)[1].strip().splitlines()
    assert len(ex) == 3 and "韩梅梅" not in text   # 第 4 条起被删；韩梅梅只出现在第 4 条，同时也在 receiver 名单里
    assert "level" not in text and "from_team" not in text
    assert text.startswith("---\nname: sys-howto\n")


def test_publish_preview_and_write(cfg, con, tmp_path):
    prep(cfg, con)
    root = tmp_path / "repo"
    r = team.publish(cfg, "sys-howto", root=root, con=con)
    assert r["ok"] and "某同事" in r["preview"]
    assert not (root / "shared" / "cards" / "sys-howto.md").exists()
    r = team.publish(cfg, "sys-howto", yes=True, root=root, con=con)
    assert r == {"ok": True, "path": "shared/cards/sys-howto.md"}
    assert (root / "shared" / "cards" / ".gitignore").read_text(encoding="utf-8") == ".cards.lock\n"
    dst = team.team_dir(root) / "sys-howto.md"
    assert dst.read_text(encoding="utf-8") == team.desensitize(cfg, team.load_card(cfg, "sys-howto"), con=con)
    dst.write_text("old", encoding="utf-8")
    r = team.publish(cfg, "sys-howto", yes=True, root=root, con=con)
    assert r == {"ok": False, "error": "团队里已有同名技能，要覆盖加 --replace"}
    assert dst.read_text(encoding="utf-8") == "old"
    assert team.publish(cfg, "sys-howto", yes=True, replace=True, root=root, con=con)["ok"]
    assert dst.read_text(encoding="utf-8") != "old"


def test_publish_missing_card(cfg, con, tmp_path):
    assert team.publish(cfg, "nope", yes=True, root=tmp_path, con=con) == {"ok": False, "error": "没有这个技能"}
    assert not (tmp_path / "shared").exists()


def mk(cfg, fname, text):
    cfg.cards_dir.mkdir(parents=True, exist_ok=True)
    (cfg.cards_dir / f"{fname}.md").write_text(text, encoding="utf-8")


def test_publish_rejects_bad_names(cfg, con, tmp_path):
    root = tmp_path / "repo"
    for i, bad in enumerate(("../../evil", "..", "a/b", "Abc", "x")):
        mk(cfg, f"t{i}", f"---\nname: {bad}\ntitle: x\n---\n## 规则\n- 1\n")
        assert team.publish(cfg, bad, yes=True, root=root, con=con) == {"ok": False, "error": "技能名不合法"}
    assert not list(tmp_path.rglob("evil.md")) and not (root / "shared").exists()


def test_replace_literal_and_stopwords(cfg, con):
    for s in ("李明", "系统", "张三(Tom)", "客服", "王", "会议纪要", "钱多多/Qian、孙小美"):
        add_msg(con, sender=s, content="x", key=s)
    mk(cfg, "t1", """---
name: t1
title: 李明的报表
level: 1
---
## 规则
- 李明珠不是李明；李明说的算。系统会提示，客服会回
- Tom 问了，张三(Tom)说，tom 也行，Tomato 不算，钱多多、Qian、孙小美都在
""")
    out = team.publish(cfg, "t1", root=cfg.home, con=con)
    text = out["preview"]
    assert "李明" not in text and "某同事珠" in text            # 按字面全替换，宁多勿漏
    assert "系统会提示" in text and "客服会回" in text
    assert "Tom " not in text and "tom 也行" not in text and "Tomato" in text
    assert "张三" not in text and "钱多多" not in text and "Qian" not in text and "孙小美" not in text
    assert out["replaced"]["李明"] == 4 and out["replaced"]["Tom"] == 3
    assert out["note"] == "替换是按字面做的，可能把'李明珠'这种词也换掉，请看一遍预览"
    assert "title: 某同事的报表" in text


def test_memory_failure_blocks_publish(cfg, con, monkeypatch, tmp_path):
    make_card(cfg)
    from core import memory as mem

    def boom(cfg):
        raise OSError("disk")
    monkeypatch.setattr(mem, "load_all", boom)
    r = team.publish(cfg, "sys-howto", root=tmp_path, con=con)
    assert r["ok"] is False and "记忆" in r["error"]


def test_expect_hash(cfg, con, tmp_path):
    prep(cfg, con)
    root = tmp_path / "repo"
    h = team.publish(cfg, "sys-howto", root=root, con=con)["hash"]
    p = cfg.cards_dir / "sys-howto.md"
    p.write_text(p.read_text(encoding="utf-8").replace("先给入口", "先给链接"), encoding="utf-8")
    r = team.publish(cfg, "sys-howto", yes=True, root=root, con=con, expect_hash=h)
    assert r == {"ok": False, "error": "内容变了，请重新预览"}
    h2 = team.publish(cfg, "sys-howto", root=root, con=con)["hash"]
    assert team.publish(cfg, "sys-howto", yes=True, root=root, con=con, expect_hash=h2)["ok"]


# ---------- adopt ----------
import pytest  # noqa: E402

from core import actions, cards, perms, proposals  # noqa: E402
from tests.helpers import add_team_card  # noqa: E402


def test_adopt_copies_and_does_not_overwrite(cfg, team_dir):
    src = add_team_card(team_dir, "shared-one", title="团队的", level=1)
    before = src.read_text(encoding="utf-8")
    tc = cards.load_for(cfg)[0]["shared-one"]
    mine = team.adopt(cfg, tc)
    assert mine.team is False and mine.path == cfg.cards_dir / "shared-one.md"
    text = mine.path.read_text(encoding="utf-8")
    assert "\nfrom_team: shared-one\n" in text and "level" not in text
    assert src.read_text(encoding="utf-8") == before
    mine.path.write_text(text.replace("团队的", "我改过的"), encoding="utf-8")
    again = team.adopt(cfg, tc)
    assert again.title == "我改过的"                            # 已有个人技能就不覆盖


def test_adopt_rejects_bad_name(cfg, team_dir):
    p = team_dir / "x.md"
    p.write_text("---\nname: ../evil\ntitle: x\n---\n## 规则\n", encoding="utf-8")
    c = cards.parse(p.read_text(encoding="utf-8"), p)
    c.team = True
    with pytest.raises(cards.CardError):
        team.adopt(cfg, c)
    assert not list(cfg.home.parent.rglob("evil.md"))


def test_auto_on_team_card_is_just_a_rule(cfg, con, team_dir):
    """团队技能放权：只在本人的权限规则里加 Start(技能)，不用复制、不动团队那份。"""
    src = add_team_card(team_dir, "shared-one")
    before = src.read_text(encoding="utf-8")
    all_ = cards.load_for(cfg)[0]
    assert actions.set_card_auto(con, cfg, all_, "shared-one", True) == {"ok": True, "auto": True}
    assert perms.started(cfg, "shared-one") and src.read_text(encoding="utf-8") == before


def test_rule_and_upgrade_on_team_card_adopt(cfg, con, team_dir):
    src = add_team_card(team_dir, "shared-one")
    before = src.read_text(encoding="utf-8")
    pid = proposals.add(con, "rule", "shared-one", "不承诺日期", {"rule": "不承诺日期"}, key="k")
    assert proposals.accept(con, cfg, cards.load_for(cfg)[0], pid) == {"ok": True}
    assert "- 不承诺日期" in cards.load_all(cfg.cards_dir)["shared-one"].section("规则")
    assert src.read_text(encoding="utf-8") == before
    add_team_card(team_dir, "shared-two")
    pid = proposals.add(con, "upgrade", "shared-two", "升级", {"feedback_id": 1}, key="u")
    assert proposals.accept(con, cfg, cards.load_for(cfg)[0], pid) == {"ok": True}
    assert perms.started(cfg, "shared-two")


def test_adopt_rejects_name_mismatch(cfg, team_dir):
    add_team_card(team_dir, "shared-one")
    tc = cards.load_for(cfg)[0]["shared-one"]
    cfg.cards_dir.mkdir(parents=True, exist_ok=True)
    (cfg.cards_dir / "shared-one.md").write_text("---\nname: other\ntitle: x\nlevel: 0\n---\n", encoding="utf-8")
    with pytest.raises(cards.CardError, match="名字不一致"):
        team.adopt(cfg, tc)


def test_names_include_at_me_and_meeting_names(cfg):
    cfg.at_me = ("@小爱",)
    cfg.extra["meetings"] = {"me_names": ["丽丝", "Alice", "所有人"]}
    names = team._names(cfg, None)
    assert {"小爱", "丽丝", "Alice"} <= set(names) and "所有人" not in names


TOOLS_CARD = """---
name: ones-x
title: ONES 张伟
level: 0
hints: [张伟的活]
tools: [Bash(ickey-ops-cli ones message * *)=internal]
---
## 怎么做
找张伟
"""


def test_tools_and_hints_lines_not_renamed(cfg, con):
    cfg.cards_dir.mkdir(parents=True, exist_ok=True)
    (cfg.cards_dir / "ones-x.md").write_text(TOOLS_CARD, encoding="utf-8")
    add_msg(con, sender="张伟", content="x")
    text = team.desensitize(cfg, team.load_card(cfg, "ones-x"), con=con)
    assert "hints: [张伟的活]" in text and "tools: [Bash(ickey-ops-cli ones message * *)=internal]" in text
    assert "找某同事" in text and "title: ONES 某同事" in text


def test_publish_refuses_broken_card_after_desensitize(cfg, con, monkeypatch, tmp_path):
    make_card(cfg)
    monkeypatch.setattr(team, "_desensitize", lambda cfg, card, con=None: ("---\nname: \n---\n", {}))
    r = team.publish(cfg, "sys-howto", con=con, root=tmp_path)
    assert r == {"ok": False, "error": "脱敏后技能写坏了，没发布"}
    r = team.publish(cfg, "sys-howto", yes=True, con=con, root=tmp_path)
    assert r["ok"] is False and not (tmp_path / "shared" / "cards" / "sys-howto.md").exists()
