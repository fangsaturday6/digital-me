import pytest

from core import cards
from tests.helpers import add_card


def test_parse_and_section(cfg):
    p = add_card(cfg, "system-howto", "答同事系统用法", level=1)
    c = cards.parse(p.read_text(encoding="utf-8"), p)
    assert (c.name, c.title, c.actions) == ("system-howto", "答同事系统用法", ["wecom.send_text"])
    assert c.section("什么情况算这类活") == "同事问系统怎么用"
    assert c.section("规则") == "- 先给入口再给步骤"
    assert c.section("不存在") == ""


def test_comment_after_value_ignored():
    c = cards.parse("---\nname: a\ntitle: 甲   # 注释\n---\n正文")
    assert c.title == "甲" and c.body == "正文"


def test_bad_header_raises():
    with pytest.raises(ValueError):
        cards.parse("没有头")
    with pytest.raises(ValueError):
        cards.parse("---\ntitle: x\n---\n")


def test_load_all_and_strip_old_level(cfg):
    """旧技能头信息里的 level 读的时候不管，搬家时去掉（放权在权限规则里）。"""
    add_card(cfg, "a")
    add_card(cfg, "b")
    all_ = cards.load_all(cfg.cards_dir)
    assert sorted(all_) == ["a", "b"]
    p = all_["a"].path
    p.write_text(p.read_text(encoding="utf-8").replace("title: a\n", "title: a\nlevel: 1\n"), encoding="utf-8")
    assert cards.load_all(cfg.cards_dir)["a"].title == "a"
    assert cards.strip_level(p) and "level" not in p.read_text(encoding="utf-8")
    assert not cards.strip_level(p)
    assert cards.load_all(cfg.cards_dir)["a"].section("规则") == "- 先给入口再给步骤"


def test_load_all_missing_dir(tmp_path):
    assert cards.load_all(tmp_path / "nope") == {}


def test_prompt_summary(cfg):
    assert "还没有技能" in cards.prompt_summary({})
    add_card(cfg, "a", "答系统用法")
    s = cards.prompt_summary(cards.load_all(cfg.cards_dir))
    assert "### a（答系统用法）" in s and "先给入口" in s


def test_crlf_card():
    c = cards.parse("---\r\nname: a\r\ntitle: 甲\r\n---\r\n## 规则\r\n- x\r\n")
    assert c.name == "a" and c.title == "甲" and c.section("规则") == "- x"


def test_bad_prepare_mentions_file():
    with pytest.raises(ValueError, match="a.md.*prepare"):
        cards.parse("---\nname: a\nprepare: x\n---\n", "a.md")


def test_load_all_safe_skips_bad_cards(cfg):
    add_card(cfg, "good")
    (cfg.cards_dir / "bad.md").write_text("没有头", encoding="utf-8")
    (cfg.cards_dir / "bad2.md").write_text("---\nname: x\nmode: abc\n---\n", encoding="utf-8")
    got, errors = cards.load_all_safe(cfg.cards_dir)
    assert list(got) == ["good"]
    assert len(errors) == 2
    assert errors[0].startswith("技能 bad.md 写错了：") and "开头缺少" in errors[0]
    assert errors[1].startswith("技能 bad2.md 写错了：") and "mode" in errors[1]
    with pytest.raises(ValueError):
        cards.load_all(cfg.cards_dir)


def test_load_all_safe_missing_dir(tmp_path):
    assert cards.load_all_safe(tmp_path / "none") == ({}, [])


def test_append_rule_is_atomic(cfg, monkeypatch):
    add_card(cfg, "a")
    c = cards.load_all(cfg.cards_dir)["a"]
    before = c.path.read_text(encoding="utf-8")

    def boom(*a):
        raise OSError("磁盘满了")

    monkeypatch.setattr(cards.os, "replace", boom)
    with pytest.raises(OSError):
        cards.append_rule(c, "x")
    assert c.path.read_text(encoding="utf-8") == before


def test_append_rule_into_existing_section(cfg):
    add_card(cfg, "a")
    c = cards.load_all(cfg.cards_dir)["a"]
    cards.append_rule(c, "回复里不承诺具体日期")
    again = cards.load_all(cfg.cards_dir)["a"]
    assert again.section("规则") == "- 先给入口再给步骤\n- 回复里不承诺具体日期"
    assert again.section("什么情况算这类活") == "同事问系统怎么用"
    assert c.section("规则") == again.section("规则")       # 内存里的技能也同步了


def test_append_rule_creates_section_and_keeps_order(cfg):
    add_card(cfg, "b", body="## 什么情况算这类活\n开权限\n\n## 例子\n- 张三要报价菜单\n")
    c = cards.load_all(cfg.cards_dir)["b"]
    cards.append_rule(c, "先确认角色名")
    again = cards.load_all(cfg.cards_dir)["b"]
    assert again.section("规则") == "- 先确认角色名"
    assert again.section("例子") == "- 张三要报价菜单"





def test_create_card(cfg):
    c = cards.create_card(cfg.cards_dir, "erp-permission", "ERP 开权限", "有人要开菜单权限", "按申请单勾菜单",
                          ["先确认角色名"], ["张三：开报价菜单"])
    assert (c.name, c.title) == ("erp-permission", "ERP 开权限") and "level" not in c.path.read_text(encoding="utf-8")
    assert c.section("什么情况算这类活") == "有人要开菜单权限"
    assert c.section("规则") == "- 先确认角色名"
    assert c.section("例子") == "- 张三：开报价菜单"
    assert "erp-permission" in cards.load_all(cfg.cards_dir)


def test_create_card_rejects_bad_or_duplicate_name(cfg):
    for bad in ("ERP", "a", "中文", "../x", "a_b", ""):
        with pytest.raises(cards.CardError):
            cards.create_card(cfg.cards_dir, bad, "t", "w", "h", [], [])
    cards.create_card(cfg.cards_dir, "dup", "t", "w", "h", [], [])
    with pytest.raises(cards.CardError, match="已经有"):
        cards.create_card(cfg.cards_dir, "dup", "t", "w", "h", [], [])


def test_create_card_sanitizes_title_and_lines(cfg):
    c = cards.create_card(cfg.cards_dir, "x1", "答复 #1\n流程", "w", "h", ["规则\n两行"], ["例子\n两行"])
    assert c.title == "答复 ＃1 流程"
    assert c.section("规则") == "- 规则 两行"
    assert c.section("例子") == "- 例子 两行"


def test_append_rule_is_idempotent(cfg):
    add_card(cfg, "a")
    c = cards.load_all(cfg.cards_dir)["a"]
    cards.append_rule(c, "先给入口再给步骤")
    cards.append_rule(c, "新规则")
    cards.append_rule(c, "新规则")
    assert cards.load_all(cfg.cards_dir)["a"].section("规则") == "- 先给入口再给步骤\n- 新规则"


def test_create_card_when_how_cannot_make_headings(cfg):
    c = cards.create_card(cfg.cards_dir, "h1", "t", "## 例子", "# 步骤", [], [])
    assert c.section("什么情况算这类活") == "＃＃ 例子"
    assert c.section("怎么做") == "＃ 步骤"
    assert c.section("例子") == ""


def test_create_card_bracket_title(cfg):
    c = cards.create_card(cfg.cards_dir, "h2", "[ERP]", "w", "h", [], [])
    assert c.title == "【ERP】"
    assert cards.load_all(cfg.cards_dir)["h2"].title == "【ERP】"


def test_load_for_personal_first(cfg, team_dir):
    from tests.helpers import add_team_card
    add_card(cfg, "mine", title="我的", level=1)
    add_team_card(team_dir, "mine", title="团队同名", level=1)
    add_team_card(team_dir, "shared-one", title="团队的", level=1)
    (team_dir / "bad.md").write_text("no header", encoding="utf-8")
    got, errors = cards.load_for(cfg)
    assert got["mine"].title == "我的" and got["mine"].team is False
    assert got["shared-one"].team is True
    assert any("bad.md" in e for e in errors)


def test_load_for_team_disabled_or_missing(cfg, team_dir):
    from tests.helpers import add_team_card
    add_team_card(team_dir, "shared-one")
    cfg.extra["team"] = {"enabled": False}
    assert "shared-one" not in cards.load_for(cfg)[0]
    cfg.extra.pop("team")
    import shutil
    shutil.rmtree(team_dir)
    assert cards.load_for(cfg) == ({}, [])


def test_card_work_fields(tmp_path):
    c = cards.parse("---\nname: x\ntitle: X\nlevel: 0\nactions: []\nhints: [回答采购数字人]\n"
                    "tools: [mcp__digital-buyer__db_get_ticket=read, Bash(ickey-ops-cli ones message * *)=internal]\n"
                    "prepare: manual\n---\n正文")
    assert c.hints == ["回答采购数字人"]
    assert c.tools == [("mcp__digital-buyer__db_get_ticket", 0), ("Bash(ickey-ops-cli ones message * *)", 1)]
    assert c.prepare == "manual" and c.mode == "headless"


def test_card_work_defaults():
    c = cards.parse("---\nname: x\n---\n")
    assert c.tools == [] and c.hints == [] and c.prepare == "auto" and c.mode == "headless"


@pytest.mark.parametrize("line", ["tools: [Read=read]", "prepare: sometimes", "mode: gui"])
def test_card_work_fields_bad(line):
    with pytest.raises(ValueError):
        cards.parse(f"---\nname: x\n{line}\n---\n")


def test_bad_tools_skipped_not_fatal(cfg):
    (cfg.cards_dir / "bad.md").write_text("---\nname: bad\ntools: [Read=read]\n---\n", encoding="utf-8")
    got, errors = cards.load_all_safe(cfg.cards_dir)
    assert "bad" not in got and "tools 第 1 条" in errors[0]
