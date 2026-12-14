from core import cards, proposals, store
from tests.helpers import add_card


def test_add_is_idempotent_by_key(con):
    assert proposals.add(con, "rule", "a", "规则一", {"rule": "规则一"}, key="a|规则一", now=1)
    assert proposals.add(con, "rule", "a", "规则一", {"rule": "规则一"}, key="a|规则一", now=2) is None
    ps = proposals.list_open(con)
    assert len(ps) == 1 and ps[0]["body"] == {"rule": "规则一"} and ps[0]["kind"] == "rule"
    assert proposals.has_open(con, "rule", "a") and not proposals.has_open(con, "upgrade", "a")


def test_accept_rule_appends_to_card(cfg, con):
    add_card(cfg, "a")
    pid = proposals.add(con, "rule", "a", "不承诺日期", {"rule": "不承诺日期"}, key="k")
    assert proposals.accept(con, cfg, cards.load_all(cfg.cards_dir), pid) == {"ok": True}
    assert "- 不承诺日期" in cards.load_all(cfg.cards_dir)["a"].section("规则")
    assert proposals.accept(con, cfg, cards.load_all(cfg.cards_dir), pid)["error"] == "这条提议已经处理过了"
    assert proposals.list_open(con) == []


def test_accept_card_creates_file_and_retags_open_items(cfg, con):
    con.execute("insert into items(id,kind,card,hint,status) values"
                "('t1','todo','','开权限','open'),('t2','todo','','开权限','done')")
    body = {"name": "erp-permission", "title": "ERP 开权限", "when": "w", "how": "h", "rules": [],
            "examples": ["张三：开菜单"], "item_ids": ["t1", "t2"]}
    pid = proposals.add(con, "card", "", "新技能", body, key="erp-permission")
    assert proposals.accept(con, cfg, {}, pid) == {"ok": True}
    assert "erp-permission" in cards.load_all(cfg.cards_dir)
    rows = {r["id"]: (r["card"], r["hint"]) for r in con.execute("select id, card, hint from items")}
    assert rows == {"t1": ("erp-permission", ""), "t2": ("", "开权限")}


def test_accept_card_name_taken_keeps_open(cfg, con):
    add_card(cfg, "erp-permission")
    body = {"name": "erp-permission", "title": "t", "when": "w", "how": "h", "rules": [], "examples": [],
            "item_ids": []}
    pid = proposals.add(con, "card", "", "新技能", body, key="x")
    con.commit()   # add 不提交，由调用方负责；否则 accept 里的 rollback 会把提议一起回滚
    r = proposals.accept(con, cfg, cards.load_all(cfg.cards_dir), pid)
    assert r["ok"] is False and "已经有" in r["error"]
    assert proposals.list_open(con)[0]["id"] == pid


def test_accept_upgrade_and_reject_snoozes(cfg, con):
    add_card(cfg, "a")
    pid = proposals.add(con, "upgrade", "a", "升级", {"feedback_id": 7}, key="a|7")
    assert proposals.accept(con, cfg, cards.load_all(cfg.cards_dir), pid) == {"ok": True}
    from core import perms
    assert perms.started(cfg, "a")
    pid2 = proposals.add(con, "upgrade", "a", "升级", {"feedback_id": 9}, key="a|9")
    assert proposals.reject(con, pid2) == {"ok": True}
    assert store.meta_get(con, "upgrade_snooze:a") == "9"
    assert proposals.reject(con, pid2)["error"] == "这条提议已经处理过了"


def test_accept_missing_card_or_proposal(cfg, con):
    pid = proposals.add(con, "rule", "gone", "r", {"rule": "r"}, key="k2")
    assert proposals.accept(con, cfg, {}, pid)["error"] == "这个技能已经不在了"
    assert proposals.list_open(con)[0]["id"] == pid
    assert proposals.accept(con, cfg, {}, "p-rule-0000000000")["error"] == "找不到这条提议"
    assert proposals.reject(con, "p-rule-0000000000")["error"] == "找不到这条提议"


def test_accept_broken_card_file_rolls_back(cfg, con):
    p = add_card(cfg, "a")
    all_ = cards.load_all(cfg.cards_dir)
    p.write_text("坏了", encoding="utf-8")
    pid = proposals.add(con, "rule", "a", "r", {"rule": "r"}, key="k3")
    con.commit()
    r = proposals.accept(con, cfg, all_, pid)
    assert r == {"ok": False, "error": "改技能没成功，技能文件可能写坏了"}
    assert proposals.list_open(con)[0]["id"] == pid


def test_accept_card_unexpected_error_rolls_back(cfg, con, monkeypatch):
    import pytest
    con.execute("insert into items(id,kind,card,hint,status) values('t1','todo','','开权限','open')")
    body = {"name": "erp-permission", "title": "t", "when": "w", "how": "h", "rules": [], "examples": [],
            "item_ids": ["t1"]}
    pid = proposals.add(con, "card", "", "新技能", body, key="x")
    con.commit()

    def boom(*a, **k):
        raise TypeError("意外")

    monkeypatch.setattr(cards, "create_card", boom)
    with pytest.raises(TypeError):
        proposals.accept(con, cfg, {}, pid)
    assert proposals.list_open(con)[0]["id"] == pid
    assert not con.in_transaction
    assert con.execute("select card from items where id='t1'").fetchone()[0] == ""


def test_accept_rule_db_error_keeps_open(cfg, con, monkeypatch):
    import sqlite3

    import pytest
    add_card(cfg, "a")
    pid = proposals.add(con, "rule", "a", "r", {"rule": "r"}, key="k9")
    con.commit()

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cards, "append_rule", boom)
    with pytest.raises(sqlite3.OperationalError):
        proposals.accept(con, cfg, cards.load_all(cfg.cards_dir), pid)
    assert proposals.list_open(con)[0]["id"] == pid
    assert not con.in_transaction


def test_accept_card_commit_failure_removes_new_file(cfg, con):
    import pytest
    body = {"name": "erp-permission", "title": "t", "when": "w", "how": "h", "rules": [], "examples": [],
            "item_ids": []}
    pid = proposals.add(con, "card", "", "新技能", body, key="x")
    con.commit()

    class FailCommit:
        def __init__(self, c):
            self.c = c

        def commit(self):
            raise RuntimeError("提交失败")

        def __getattr__(self, n):
            return getattr(self.c, n)

    with pytest.raises(RuntimeError):
        proposals.accept(FailCommit(con), cfg, {}, pid)
    assert not (cfg.cards_dir / "erp-permission.md").exists()
    assert proposals.list_open(con)[0]["id"] == pid


def test_accept_fact_writes_memory(cfg, con):
    from core import memory
    pid = proposals.add(con, "fact", "", "寄售要加底色", {"fact": "寄售要加底色"}, key="f1")
    con.commit()
    assert proposals.accept(con, cfg, {}, pid) == {"ok": True}
    assert [m.body.strip() for m in memory.load_all(cfg).values()] == ["寄售要加底色"]


def test_accept_fact_write_failure_rolls_back(cfg, con, monkeypatch):
    from core import memory

    def boom(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(memory, "add_fact", boom)
    pid = proposals.add(con, "fact", "", "寄售要加底色", {"fact": "寄售要加底色"}, key="f1")
    con.commit()
    assert proposals.accept(con, cfg, {}, pid) == {"ok": False, "error": "记忆没写上"}
    assert proposals.list_open(con)[0]["id"] == pid
