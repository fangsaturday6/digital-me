import json

import pytest

from core import cards, llm, skills, store, talk
from tests.helpers import add_card, fake_llm
from tests.test_talk import item
from tests.test_web import call, server  # noqa: F401

DRAFT = {"name": "log-hours", "title": "登记工时", "when": "要补工时", "how": "1. 先查\n# 2. 再登\n\n3. 核对", "rules": ["先给清单", "key was_ak_abcdefgh1234"]}


def done_talk(con, id="t1", status="idle"):
    item(con, id, title="补工时", hint="登记工时")
    tid = con.execute("insert into talks(item_id,status,created_at,updated_at) values(?,?,1,1)", (id, status)).lastrowid
    talk.add_event(con, tid, "user", text="登到 #66642")
    talk.add_event(con, tid, "tool", tool="Bash", what="ls")
    talk.add_event(con, tid, "out", bad=False, text="输出" * 400)
    talk.add_event(con, tid, "say", text="登好了 was_ak_abcdefgh1234")
    con.commit()
    return tid


def test_draft_reads_talk_and_writes_nothing(cfg, con):
    done_talk(con)
    f = fake_llm(DRAFT)
    r = skills.draft(con, cfg, {}, f, "t1")
    assert r["ok"] and r["draft"]["name"] == "log-hours" and "was_ak_abcdefgh1234" not in json.dumps(r)
    p = f.calls[0]["prompt"]
    assert "登到 #66642" in p and "登好了" in p and "was_ak_abcdefgh1234" not in p
    assert not list(cfg.cards_dir.glob("*.md")) and store.get_item(con, "t1")["card"] == ""


def test_transcript_drops_tools_before_words(cfg, con, monkeypatch):
    tid = done_talk(con)
    monkeypatch.setattr(skills, "TEXT_MAX", 100)
    t = skills.transcript(con, cfg, tid)
    assert "登到 #66642" in t and "登好了" in t and "[输出]" not in t


@pytest.mark.parametrize("res", [llm.LLMError("x"), {}, {"title": "", "when": "a", "how": "b"}, []])
def test_draft_failure_is_plain(cfg, con, res):
    done_talk(con)
    assert skills.draft(con, cfg, {}, fake_llm(res), "t1") == {"ok": False, "error": "没整理出来，再试一次"}


def test_not_ready(cfg, con):
    f = fake_llm(DRAFT)
    assert skills.draft(con, cfg, {}, f, "no")["error"] == "找不到这条"
    item(con, "t0")
    assert "还没办过" in skills.draft(con, cfg, {}, f, "t0")["error"]
    done_talk(con, "t2", "running")
    assert "正在办" in skills.save(con, cfg, {}, "t2", DRAFT)["error"]
    assert not f.calls


def test_save_and_next_talk_carries_it(cfg, con):
    done_talk(con)
    body = {**DRAFT, "rules": "- 先给清单\n核对"}
    assert skills.save(con, cfg, {}, "t1", body) == {"ok": True, "name": "log-hours"}
    c = cards.load_for(cfg)[0]["log-hours"]
    assert c.section("怎么做") == "1. 先查\n＃ 2. 再登\n3. 核对" and c.section("规则") == "- 先给清单\n- 核对"
    it = store.get_item(con, "t1")
    assert (it["card"], it["hint"]) == ("log-hours", "")
    b = talk.skill_block(cfg, it)
    assert "登记工时" in b and "3. 核对" in b
    assert "已经归到" in skills.save(con, cfg, {}, "t1", body)["error"]
    item(con, "plain")
    assert talk.skill_block(cfg, store.get_item(con, "plain")) == ""


def test_save_checks_fields_and_name(cfg, con):
    done_talk(con)
    body = {**DRAFT, "rules": ""}
    assert skills.save(con, cfg, {}, "t1", {**body, "how": " "})["field"] == "how"
    assert skills.save(con, cfg, {}, "t1", {**body, "title": "长" * 21})["field"] == "title"
    assert skills.save(con, cfg, {}, "t1", {**body, "when": 1})["error"] == "请求格式不对"
    add_card(cfg, "log-hours")
    r = skills.save(con, cfg, cards.load_for(cfg)[0], "t1", {**body, "name": "log-hours"})
    assert r["ok"] and r["name"].startswith("skill-")


def test_skill_api(server, con, cfg):  # noqa: F811
    base, app = server
    app.llm = fake_llm(DRAFT)
    done_talk(con)
    code, r = call(base, "/api/items/t1/skill-draft", {})
    assert code == 200 and r["draft"]["title"] == "登记工时"
    assert call(base, "/api/items/t1/skill", r["draft"]) == (200, {"ok": True, "name": "log-hours"})
    assert call(base, "/api/items/zz/skill-draft", {})[0] == 404
    html = call(base, "/")[1]
    assert all(f'id="{k}"' in html for k in ("dlg-skill", "skill-title", "skill-how", "skill-save", "skill-cancel"))
