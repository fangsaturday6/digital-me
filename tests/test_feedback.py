from core import cards, feedback, store
from tests.helpers import add_card


def item(card="a", kind="reply", id_="i1"):
    return {"id": id_, "card": card, "kind": kind}


def test_upgrade_ready_after_10_adopted(cfg, con):
    add_card(cfg, "a")
    c = cards.load_all(cfg.cards_dir)["a"]
    for i in range(9):
        feedback.record(con, item(id_=f"i{i}"), "adopted")
    assert not feedback.upgrade_ready(con, c)
    feedback.record(con, item(), "bypassed")          # 不计入
    assert not feedback.upgrade_ready(con, c)
    feedback.record(con, item(), "adopted")
    assert feedback.upgrade_ready(con, c)


def test_one_edit_blocks_upgrade(cfg, con):
    add_card(cfg, "a")
    c = cards.load_all(cfg.cards_dir)["a"]
    feedback.record(con, item(), "edited", before="草稿", after="改后")
    for i in range(9):
        feedback.record(con, item(id_=f"i{i}"), "adopted")
    assert not feedback.upgrade_ready(con, c)


def test_correction_no_longer_demotes(cfg, con):
    from core import perms
    add_card(cfg, "a", level=1)
    all_ = cards.load_all(cfg.cards_dir)
    assert feedback.apply(con, all_, item(), "adopted") is False
    assert feedback.apply(con, all_, item(), "corrected") is False
    assert perms.started(cfg, "a")


def test_unsorted_item_never_demotes(cfg, con):
    assert feedback.apply(con, {}, item(card=""), "rejected") is False


def test_stats(cfg, con):
    add_card(cfg, "a", "答系统用法")
    feedback.record(con, item(), "adopted")
    feedback.record(con, item(), "rejected", reason="理解错了")
    s = feedback.stats(con, cards.load_all(cfg.cards_dir), cfg)
    assert s == [{"name": "a", "title": "答系统用法", "auto": False, "upgrade_ready": False,
                  "recent": {"adopted": 1, "edited": 0, "rejected": 1, "corrected": 0}}]


def test_upgrade_snooze(cfg, con):
    add_card(cfg, "a")
    c = cards.load_all(cfg.cards_dir)["a"]
    for i in range(10):
        feedback.record(con, item(id_=f"i{i}"), "adopted")
    assert feedback.upgrade_ready(con, c)
    store.meta_set(con, "upgrade_snooze:a", feedback.last_counted_id(con, "a"))
    assert not feedback.upgrade_ready(con, c)
    for i in range(9):
        feedback.record(con, item(id_=f"j{i}"), "adopted")
    assert not feedback.upgrade_ready(con, c)
    feedback.record(con, item(id_="j9"), "adopted")
    assert feedback.upgrade_ready(con, c)


def test_last_counted_id_ignores_bypassed(cfg, con):
    feedback.record(con, item(), "adopted")
    first = con.execute("select max(id) from feedback").fetchone()[0]
    feedback.record(con, item(), "bypassed")
    assert feedback.last_counted_id(con, "a") == first
    assert feedback.last_counted_id(con, "nope") == 0
