import pytest

from core import store


def msg(**kw):
    m = {"key": "k1", "source": "wecom", "channel": "internal_direct", "conv": "p:internal_direct:张三",
         "room_id": None, "sender": "张三", "sender_no": None, "receiver": "爱丽丝", "msg_time": 100,
         "msg_type": "text", "content": "在吗", "inbound": 1, "at_me": 0}
    m.update(kw)
    return m


def test_insert_dedupes(con):
    assert store.insert_message(con, msg()) == 1
    assert store.insert_message(con, msg()) == 0
    assert con.execute("select count(*) from messages").fetchone()[0] == 1


def test_sender_no_backfilled(con):
    store.insert_message(con, msg())
    store.insert_message(con, msg(sender_no="E1"))
    assert con.execute("select sender_no from messages").fetchone()[0] == "E1"


def test_meta_roundtrip(con):
    assert store.meta_get(con, "x", "d") == "d"
    store.meta_set(con, "x", 5)
    store.meta_set(con, "x", 6)
    assert store.meta_get(con, "x") == "6"


def test_update_item(con):
    con.execute("insert into items(id,kind,status) values('i1','todo','open')")
    store.update_item(con, "i1", status="done", updated_at=9)
    it = store.get_item(con, "i1")
    assert (it["status"], it["updated_at"]) == ("done", 9)
    assert store.get_item(con, "nope") is None


def test_wal_reader_not_blocked(cfg):
    a = store.connect(cfg.db_path)
    b = store.connect(cfg.db_path)
    assert a.execute("pragma journal_mode").fetchone()[0] == "wal"
    store.insert_message(a, msg())  # 未 commit
    assert b.execute("select count(*) from messages").fetchone()[0] == 0
    a.commit()
    assert b.execute("select count(*) from messages").fetchone()[0] == 1
    a.close()
    b.close()


def test_insert_message_requires_key(con):
    with pytest.raises(ValueError):
        store.insert_message(con, {**msg(), "key": ""})
    with pytest.raises(ValueError):
        store.insert_message(con, {k: v for k, v in msg().items() if k != "key"})


def test_old_db_gets_orig_columns(cfg):
    import sqlite3
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(cfg.db_path)
    old.executescript("""create table items(
      id text primary key, kind text, source text, conv text, channel text, card text default '', hint text default '',
      title text, place text, to_name text, draft text, action text, ask text, status text default 'open',
      auto int default 0, created_at int, updated_at int, last_msg_time int, sent_text text, ext_id text,
      send_status text, archived int default 0);
      insert into items(id,kind,title,action,status) values('t1','todo','旧待办','旧内容','open');""")
    old.commit()
    old.close()
    con = store.connect(cfg.db_path)
    cols = [r["name"] for r in con.execute("pragma table_info(items)")]
    assert "orig_title" in cols and "orig_action" in cols
    row = store.get_item(con, "t1")
    assert (row["title"], row["orig_title"]) == ("旧待办", None)           # 旧数据原样保留
    con.close()
    store.connect(cfg.db_path).close()                                    # 再连一次不报错（幂等）


def test_proposals_table_and_feedback_distilled(con):
    con.execute("insert into proposals(id,kind,card,title,body,status,created_at) "
                "values('p1','rule','a','t','{}','open',1)")
    con.execute("insert into feedback(item_id,card,kind,outcome,at) values('i','a','reply','edited',1)")
    assert con.execute("select distilled from feedback").fetchone()[0] == 0
    assert con.execute("select status from proposals").fetchone()[0] == "open"


def test_old_feedback_table_gets_distilled(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    old = sqlite3.connect(p)
    old.execute("create table feedback(id integer primary key autoincrement, item_id text, card text, kind text, "
                "outcome text, reason text default '', before text default '', after text default '', at int)")
    old.execute("insert into feedback(item_id,card,kind,outcome,at) values('i','a','reply','edited',1)")
    old.commit()
    old.close()
    con = store.connect(p)
    assert con.execute("select distilled from feedback").fetchone()[0] == 0
    con.close()
    store.connect(p).close()   # 再连一次不报错


def test_insert_message_processed_flag(con):
    from core import store as st
    base = {"source": "wecom", "channel": "internal_direct", "conv": "c", "msg_time": 1, "content": "x", "inbound": 1}
    assert st.insert_message(con, {**base, "key": "a"}) == 1
    assert st.insert_message(con, {**base, "key": "b"}, processed=1) == 1
    got = {r["key"]: r["processed"] for r in con.execute("select key, processed from messages")}
    assert got == {"a": 0, "b": 1}


def test_runs_table(con):
    rid = con.execute("insert into runs(item_id,card,status,created_at,updated_at) values('t1','c','want',1,1)").lastrowid
    r = store.get_run(con, rid)
    assert r["status"] == "want" and r["plan"] == "" and r["calls"] == "[]" and r["auto"] == 0
    assert store.get_run(con, 999) is None


def test_old_merged_items_move_into_parts(tmp_path):
    """旧库里 status='merged' 的事，打开时挪进 item_parts，事情表里不再有「已合并」。"""
    import sqlite3
    p = tmp_path / "old.db"
    con = store.connect(p)
    for i, (st, into) in enumerate([("open", ""), ("merged", "a")]):
        con.execute("insert into items(id,kind,source,conv,title,status,merged_into,created_at,msg_keys) values(?,?,?,?,?,?,?,?,?)",
                    ("ab"[i], "todo", "wecom", f"c{i}", f"事{i}", st, into, i, '["k"]'))
    con.commit()
    con.close()
    con = store.connect(p)
    assert [r["id"] for r in con.execute("select id from items")] == ["a"]
    assert [(r["id"], r["item_id"], r["conv"]) for r in store.parts(con, "a")] == [("b", "a", "c1")]
    assert isinstance(con, sqlite3.Connection)
