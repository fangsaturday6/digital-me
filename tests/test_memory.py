import re

import pytest

from core import memory

CLAUDE_STYLE = """---
name: ones-pm
description: ONES 地址是 pj.example.com
metadata:
  type: reference
---
- 地址：pj.example.com
"""


def test_parse_claude_code_style(cfg, tmp_path):
    p = tmp_path / "ones-pm.md"
    p.write_text(CLAUDE_STYLE, encoding="utf-8")
    m = memory.parse(p.read_text(encoding="utf-8"), p)
    assert (m.name, m.type, m.description, m.meta) == ("ones-pm", "reference", "ONES 地址是 pj.example.com", {})
    assert m.body.strip() == "- 地址：pj.example.com"
    assert memory.parse(memory.render(m), p) == m


def test_save_load_index_delete(cfg):
    m = memory.Mem(name=memory.slug("person", "张三"), type="person", description="张三 · 采购部",
                   meta={"key": "张三", "updated": "2026-11-30"}, body="- 部门：采购部\n", path=None)
    saved = memory.save(cfg, m)
    assert saved.path.parent == cfg.memory_dir and saved.path.name == f"{m.name}.md"
    all_ = memory.load_all(cfg)
    assert all_[m.name].meta["key"] == "张三" and all_[m.name].body == "- 部门：采购部\n"
    index = (cfg.memory_dir / "MEMORY.md").read_text(encoding="utf-8")
    assert f"- [张三 · 采购部]({m.name}.md) — person" in index
    assert memory.delete(cfg, m.name) is True and memory.load_all(cfg) == {}
    assert memory.delete(cfg, m.name) is False


def test_bad_file_skipped(cfg):
    cfg.memory_dir.mkdir(parents=True, exist_ok=True)
    (cfg.memory_dir / "bad.md").write_text("没有头", encoding="utf-8")
    assert memory.load_all(cfg) == {}


def test_slug_is_stable_ascii():
    assert memory.slug("person", "张三") == memory.slug("person", "张三")
    assert memory.slug("person", "张三").startswith("person-") and memory.slug("person", "张三").isascii()


def test_parse_rejects_missing_type(tmp_path):
    with pytest.raises(ValueError):
        memory.parse("---\nname: a\ndescription: b\n---\nx", tmp_path / "a.md")


T = "2026-11-30"


def test_person_create_update_and_change_log(cfg):
    m, changes = memory.upsert_person(cfg, "张三", {"部门": "财务部", "角色": "主管", "生日": "x"}, "wecom c1", T)
    assert changes == [] and "- 部门：财务部" in m.body and "生日" not in m.body
    assert m.description == "张三 · 财务部 · 主管"
    m2, changes = memory.upsert_person(cfg, "张三", {"部门": "采购部"}, "wecom c2", "2026-12-01")
    assert changes == ["部门：财务部 → 采购部"]
    assert "- 部门：采购部" in m2.body and "- 2026-12-01 部门：财务部 → 采购部" in m2.body
    assert len(memory.load_all(cfg)) == 1


def test_person_fields_masked(cfg):
    m, _ = memory.upsert_person(cfg, "李四", {"备注": "电话13812345678"}, "s", T)
    assert "13812345678" not in m.body


def test_commitment_dedupe_default_due_and_status(cfg):
    c = memory.add_commitment(cfg, "王五", "排期后同步", "", "mine", "s", T)
    assert c.meta["due"] == "" and "期限" not in c.body and c.meta["status"] == "open" and c.description == "答应王五：排期后同步"
    assert memory.add_commitment(cfg, "王五", "排期后同步", "2026-12-05", "mine", "s", T) is None
    t = memory.add_commitment(cfg, "王五", "回复排期", "2026-12-02", "theirs", "s", T)
    assert t.description == "等王五：回复排期"
    assert memory.set_commitment_status(cfg, c.name, "done", today=T) is True
    assert memory.load_all(cfg)[c.name].meta["status"] == "done"
    assert memory.add_commitment(cfg, "王五", "排期后同步", "", "mine", "s", T) is None   # 7 天内办完的同一件事不再新建
    assert memory.add_commitment(cfg, "王五", "排期后同步", "", "mine", "s", "2026-12-08") is not None   # 过了 7 天算新的


def test_fact_touch_and_stale(cfg):
    f = memory.add_fact(cfg, "寄售价格单元格要加底色，李四已同意", "proposal p1", "2026-08-01")
    stale = lambda day: memory.memory_json(cfg, day)["facts"][0]["stale"]   # noqa: E731
    assert not stale("2026-10-01") and stale("2026-11-30")
    memory.touch(cfg, [f.name], "2026-11-30")
    assert not stale("2026-11-30")


def test_keywords_drop_stop_chars_and_short_english():
    kws = memory.keywords("一下这个怎么处理")
    assert "下这" not in kws and "个怎" not in kws and "处理" in kws
    kws = memory.keywords("what is the config of an API ok")
    assert "config" in kws and "api" in kws
    assert not {"what", "the", "is", "of", "an", "ok"} & kws


def test_unknown_top_fields_kept_and_folded_description(tmp_path):
    text = ("---\nname: a\ndescription: d\noriginSessionId: abc-123\nmetadata:\n  type: user\n---\nbody\n")
    p = tmp_path / "a.md"
    m = memory.parse(text, p)
    assert m.extra == {"originSessionId": "abc-123"}
    again = memory.parse(memory.render(m), p)
    assert again == m and "originSessionId: abc-123" in memory.render(m)
    folded = "---\nname: a\ndescription: >\n  很长的\n  一段说明\nmetadata:\n  type: user\n---\nb\n"
    assert memory.parse(folded, p).description == "很长的 一段说明"


def test_extra_survives_save(cfg):
    m = memory.Mem(name="cc-one", type="user", description="d", meta={}, body="b\n",
                   extra={"originSessionId": "abc"})
    memory.save(cfg, m)
    assert memory.load_all(cfg)["cc-one"].extra == {"originSessionId": "abc"}


def test_bad_file_logged(cfg, capsys):
    cfg.memory_dir.mkdir(parents=True, exist_ok=True)
    (cfg.memory_dir / "bad.md").write_text("没有头", encoding="utf-8")
    assert memory.load_all(cfg) == {}
    err = capsys.readouterr().err
    assert "bad.md" in err and str(cfg.memory_dir) not in err


def test_person_log_heading_not_injected(cfg):
    memory.upsert_person(cfg, "李四", {"备注": "看 ## 变更记录 注入"}, "s", T)
    m2, changes = memory.upsert_person(cfg, "李四", {"部门": "采购部"}, "s", T)
    assert changes == [] and "- 备注：看 ## 变更记录 注入" in m2.body and "\n## 变更记录" not in m2.body


def test_person_field_keeps_hash(cfg):
    m, _ = memory.upsert_person(cfg, "王五", {"备注": "跟进 ONES #67176"}, "s", T)
    assert "- 备注：跟进 ONES #67176" in m.body
    m2, changes = memory.upsert_person(cfg, "王五", {"部门": "采购部"}, "s", T)
    assert changes == [] and "- 备注：跟进 ONES #67176" in m2.body


def test_person_log_heading_matched_by_whole_line(cfg):
    name = memory.slug("person", "王五")
    memory.save(cfg, memory.Mem(name=name, type="person", description="王五", meta={"key": "王五"},
                                body="- 备注：a ## 变更记录 b\n"))
    m, changes = memory.upsert_person(cfg, "王五", {"部门": "采购部"}, "s", T)
    assert changes == [] and "- 备注：a ## 变更记录 b" in m.body and "\n## 变更记录" not in m.body


def test_bad_names_rejected(cfg):
    for bad in ["../x", "a/b", "", "a b", ".hidden", "MEMORY", "memory", "Memory", "a.md", "A.MD"]:
        with pytest.raises(ValueError):
            memory.save(cfg, memory.Mem(name=bad, type="fact", description="x", meta={}))
        assert memory.delete(cfg, bad) is False
        assert memory.set_commitment_status(cfg, bad, "done") is False
    memory.touch(cfg, ["a.md", "MEMORY"], T)
    assert memory.load_all(cfg) == {}


def test_bad_today_rejected_and_due_stripped(cfg):
    for bad in ("2026/11/30", "", "2026-13-01"):
        with pytest.raises(ValueError):
            memory.upsert_person(cfg, "张三", {"部门": "x"}, "s", bad)
        with pytest.raises(ValueError):
            memory.add_commitment(cfg, "张三", "事", "", "mine", "s", bad)
        with pytest.raises(ValueError):
            memory.add_fact(cfg, "事实", "s", bad)
        with pytest.raises(ValueError):
            memory.touch(cfg, [], bad)
    c = memory.add_commitment(cfg, "张三", "事", " 2026-12-05 ", "mine", "s", T)
    assert c.meta["due"] == "2026-12-05"


def test_follow_ups_once_and_done_back(cfg, con):
    from core import actions
    c = memory.add_commitment(cfg, "王五", "排期后同步", "2026-11-01", "mine", "s", "2026-10-30")
    now = 1796000000   # 2026-11 下旬
    assert memory.follow_ups(con, cfg, now) == 1
    assert memory.follow_ups(con, cfg, now) == 0
    it = con.execute("select * from items where id=?", (f"m-{c.name}",)).fetchone()
    assert it["title"].startswith("跟进：") and it["hint"] == "跟进"
    assert actions.finish(con, {}, it["id"], "done", cfg=cfg) == {"ok": True}
    assert memory.load_all(cfg)[c.name].meta["status"] == "done"


def test_follow_ups_skip_not_due_and_theirs_drop_closes(cfg, con):
    from core import actions
    memory.add_commitment(cfg, "王五", "还没到期", "2099-01-01", "mine", "s", T)
    t = memory.add_commitment(cfg, "赵六", "回复排期", "2026-11-01", "theirs", "s", "2026-10-30")
    assert memory.follow_ups(con, cfg, 1796000000) == 1
    assert actions.finish(con, {}, f"m-{t.name}", "drop", cfg=cfg) == {"ok": True}
    assert memory.load_all(cfg)[t.name].meta["status"] == "dropped"


def test_memory_json_groups_and_fields(cfg):
    memory.upsert_person(cfg, "张三", {"部门": "采购部"}, "s", T)
    memory.add_commitment(cfg, "王五", "晚的", "2026-12-20", "mine", "s", T)
    memory.add_commitment(cfg, "王五", "早的", "2026-12-01", "theirs", "s", T)
    done = memory.add_commitment(cfg, "王五", "办完的", "2026-12-01", "mine", "s", T)
    memory.set_commitment_status(cfg, done.name, "done")
    memory.add_fact(cfg, "旧事实", "s", "2026-01-01")
    memory.save(cfg, memory.Mem(name="ones-pm", type="reference", description="ONES 地址", meta={}, body="x\n"))
    d = memory.memory_json(cfg, "2026-12-10")
    assert [p["description"] for p in d["people"]] == ["张三 · 采购部"]
    assert [c["description"] for c in d["commitments"]] == ["等王五：早的", "答应王五：晚的"]
    assert d["commitments"][0]["overdue"] is True and d["commitments"][1]["overdue"] is False
    assert d["facts"][0]["stale"] is True and [o["name"] for o in d["others"]] == ["ones-pm"]
    assert all("path" not in x for g in d.values() for x in g)


def test_import_dir_copies_and_skips(cfg, tmp_path):
    src = tmp_path / "cc"
    src.mkdir()
    (src / "MEMORY.md").write_text("- [x](ones-pm.md)\n", encoding="utf-8")
    (src / "ones-pm.md").write_text(CLAUDE_STYLE, encoding="utf-8")
    (src / "bad.md").write_text("没有头", encoding="utf-8")
    (src / "phone.md").write_text(CLAUDE_STYLE.replace("pj.example.com\n", "13812345678\n"), encoding="utf-8")
    logs = []
    assert memory.import_dir(cfg, src, log=logs.append) == 2
    assert (cfg.memory_dir / "ones-pm.md").read_text(encoding="utf-8") == CLAUDE_STYLE
    assert "13812345678" not in (cfg.memory_dir / "phone.md").read_text(encoding="utf-8")
    assert any("bad" in x for x in logs)
    assert memory.import_dir(cfg, src, log=logs.append) == 0 and any(x.startswith("跳过 ones-pm") for x in logs)
    assert "ones-pm.md" in (cfg.memory_dir / "MEMORY.md").read_text(encoding="utf-8")


# ---------- 第 2 批审查修复 ----------

def _overdue_follow_up(cfg, con, what="排期后同步", who="王五"):
    c = memory.add_commitment(cfg, who, what, "2026-11-01", "mine", "s", "2026-10-30")
    assert memory.follow_ups(con, cfg, 1796000000) == 1
    return c


def test_close_commitment_closes_follow_up(cfg, con):
    c = _overdue_follow_up(cfg, con)
    assert memory.close_commitment(con, cfg, c.name, "done") is True
    assert memory.load_all(cfg)[c.name].meta["status"] == "done"
    assert con.execute("select status from items where id=?", (f"m-{c.name}",)).fetchone()[0] == "done"
    d = _overdue_follow_up(cfg, con, what="回复报价")
    assert memory.close_commitment(con, cfg, d.name, "dropped") is True
    assert con.execute("select status from items where id=?", (f"m-{d.name}",)).fetchone()[0] == "dropped"
    assert memory.close_commitment(con, cfg, "nope", "done") is False


def test_commitment_dedupe_normalizes_what(cfg):
    assert memory.add_commitment(cfg, "王五", "排期后同步。", "", "mine", "s", T) is not None
    assert memory.add_commitment(cfg, "王五", " 排期后 同步! ", "", "mine", "s", T) is None
    assert memory.add_commitment(cfg, "赵六", "排期后同步", "", "mine", "s", T) is not None
    a = memory.add_commitment(cfg, "王五", "Send Report", "", "mine", "s", T)
    assert memory.add_commitment(cfg, "王五", "send report.", "", "mine", "s", T) is None and a is not None


def test_dropped_status_and_drop_reason(cfg, con):
    from core import actions
    a = _overdue_follow_up(cfg, con)
    assert actions.finish(con, {}, f"m-{a.name}", "drop", reason="不是我的事", cfg=cfg) == {"ok": True}
    assert memory.load_all(cfg)[a.name].meta["status"] == "dropped"
    b = _overdue_follow_up(cfg, con, what="回复报价")
    assert actions.finish(con, {}, f"m-{b.name}", "drop", reason="已经办了", cfg=cfg) == {"ok": True}
    assert memory.load_all(cfg)[b.name].meta["status"] == "done"
    assert memory.memory_json(cfg, T)["commitments"] == []


def test_finish_write_back_failure_logged(cfg, con, monkeypatch, capsys):
    from core import actions
    a = _overdue_follow_up(cfg, con)

    def boom(*a_, **k):
        raise OSError("disk")
    monkeypatch.setattr(memory, "set_commitment_status", boom)
    assert actions.finish(con, {}, f"m-{a.name}", "done", cfg=cfg) == {"ok": True}
    assert "在办事项" in capsys.readouterr().err


def test_follow_ups_repairs_missed_write_back(cfg, con):
    a = _overdue_follow_up(cfg, con)
    b = _overdue_follow_up(cfg, con, what="回复报价")
    con.execute("update items set status='done' where id=?", (f"m-{a.name}",))
    con.execute("update items set status='dropped' where id=?", (f"m-{b.name}",))
    con.commit()
    assert memory.follow_ups(con, cfg, 1796000000) == 0
    all_ = memory.load_all(cfg)
    assert all_[a.name].meta["status"] == "done" and all_[b.name].meta["status"] == "dropped"


def test_delete_moves_to_trash(cfg):
    f = memory.add_fact(cfg, "报价单导出在右上角", "s", T)
    assert memory.delete(cfg, f.name) is True
    trash = list((cfg.memory_dir / ".trash").glob(f"*-{f.name}.md"))
    assert len(trash) == 1 and "报价单导出在右上角" in trash[0].read_text(encoding="utf-8")
    assert re.fullmatch(rf"\d{{8}}-\d{{6}}-{f.name}\.md", trash[0].name)
    assert memory.load_all(cfg) == {} and f.name not in (cfg.memory_dir / "MEMORY.md").read_text(encoding="utf-8")
    g = memory.add_fact(cfg, "报价单导出在右上角", "s", T)        # 删了还能再记，再删也不撞名
    assert memory.delete(cfg, g.name) is True
    assert len(list((cfg.memory_dir / ".trash").glob("*.md"))) == 2


def test_memory_dir_gitignored():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent      # 仓库根，不受测试里换掉的 config 常量影响
    assert "users/*/memory/" in (root / ".gitignore").read_text(encoding="utf-8").splitlines()


def test_dropped_commitment_blocks_for_30_days(cfg):
    c = memory.add_commitment(cfg, "王五", "排期后同步", "", "mine", "s", T)
    assert memory.set_commitment_status(cfg, c.name, "dropped", today=T) is True
    assert memory.add_commitment(cfg, "王五", "排期后同步", "", "mine", "s", "2026-12-15") is None
    assert memory.add_commitment(cfg, "王五", "排期后同步", "", "mine", "s", "2026-12-30") is None    # 正好 30 天还拦
    assert memory.add_commitment(cfg, "王五", "排期后同步", "", "mine", "s", "2026-12-31") is not None


def test_follow_ups_repair_dropped_already_done_counts_as_done(cfg, con):
    from core import feedback
    a = _overdue_follow_up(cfg, con)
    b = _overdue_follow_up(cfg, con, what="回复报价")
    for c, reason in ((a, "已经办了"), (b, "不是我的事")):
        con.execute("update items set status='dropped' where id=?", (f"m-{c.name}",))
        feedback.record(con, con.execute("select * from items where id=?", (f"m-{c.name}",)).fetchone(),
                        "rejected", reason=reason, now=1)
    con.commit()
    memory.follow_ups(con, cfg, 1796000000)
    all_ = memory.load_all(cfg)
    assert all_[a.name].meta["status"] == "done" and all_[b.name].meta["status"] == "dropped"


def test_edit_person_locks_field_against_model(cfg):
    m, _ = memory.upsert_person(cfg, "王五", {"角色": "前端", "备注": "爱发截图"}, "s", T)
    assert memory.edit(cfg, m.name, {"角色": "后端", "备注": ""}, T) == {"ok": True}
    memory.upsert_person(cfg, "王五", {"角色": "前端", "备注": "爱发截图", "部门": "技术部"}, "s", T)
    p = memory.memory_json(cfg, T)["people"][0]
    assert p["fields"] == {"部门": "技术部", "角色": "后端", "偏好": "", "备注": ""}
    assert p["description"] == "王五 · 技术部 · 后端"
    assert memory.load_all(cfg)[m.name].meta.get("edited")


def test_edit_fact_not_overwritten_by_old_text(cfg):
    m = memory.add_fact(cfg, "入口在左边", "s", T)
    assert memory.edit(cfg, m.name, {"text": "入口在右边"}, T)["ok"]
    memory.add_fact(cfg, "入口在左边", "s", T)
    assert sorted(f["body"].strip() for f in memory.memory_json(cfg, T)["facts"]) == ["入口在右边", "入口在左边"]
    assert not memory.edit(cfg, m.name, {"text": " "}, T)["ok"]


def test_edit_waiting_keeps_dedupe(cfg):
    m = memory.add_commitment(cfg, "王五", "给文档", "", "theirs", "s", T)
    assert memory.edit(cfg, m.name, {"what": "给接口文档", "due": "2026-12-09"}, T)["ok"]
    got = memory.load_all(cfg)[m.name]
    assert got.description == "等王五：给接口文档" and got.meta["due"] == "2026-12-09"
    for what in ("给文档", "给接口文档"):
        assert memory.add_commitment(cfg, "王五", what, "", "theirs", "s", T) is None
    assert memory.edit(cfg, m.name, {"due": "明天"}, T)["error"] == "日期不对"


def test_edit_rejects_bad(cfg):
    assert memory.edit(cfg, "nope", {"text": "x"}, T)["error"] == "找不到这条记忆"
    assert memory.edit(cfg, "../x", {"text": "x"}, T)["ok"] is False
    assert memory.edit(cfg, "nope", {"text": 3}, T)["ok"] is False


def test_feedback_reaches_instructions_not_index(cfg):
    """「我的要求」不进记忆目录，所以必须全文进 CLAUDE.md（分拣关了框架记忆，只看得到这里）。"""
    from core import claude_home
    memory.add_fact(cfg, "给王总的邮件一律抄送我", "页面", "2026-12-01", why="要留底", type_="feedback")
    memory.add_fact(cfg, "ERP 在 erp.x.cn", "页面", "2026-12-01")
    idx = memory.index_block(cfg, memory.load_all(cfg))
    assert "抄送" not in idx and "ERP" in idx
    text = claude_home.render(cfg)
    assert "给王总的邮件一律抄送我（为什么：要留底）" in text and "ERP" not in text
    assert "给王总的邮件一律抄送我" in claude_home.instructions(cfg)
