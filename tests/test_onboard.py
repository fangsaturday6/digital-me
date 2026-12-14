import json
import plistlib
import tomllib
from pathlib import Path

import pytest

from core import config, onboard


def test_first_user(tmp_path):
    r = onboard.init(tmp_path, "alice", "爱丽丝", at_me=("@爱丽丝",), creds_files=("~/a.env",))
    assert r == {"ok": True, "port": 8766, "home": "users/alice"}
    home = tmp_path / "users" / "alice"
    assert (home / "cards").is_dir() and (home / "memory").is_dir()
    raw = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert raw["me"] == "爱丽丝" and raw["at_me"] == ["@爱丽丝"] and raw["port"] == 8766
    assert raw["allow_auto"] is False and raw["sources"] == ["wecom"] and raw["creds_files"] == ["~/a.env"]
    assert raw["wecom"]["ops"]["61"] == "internal_direct" and raw["wecom"]["archive_url"].startswith("https://")
    assert (home / "profile.md").read_text(encoding="utf-8").startswith("# 爱丽丝\n")
    cfg = config.load("alice", root=tmp_path)            # 框架自己能读
    assert cfg.me == "爱丽丝" and cfg.wecom["ops"]["59"] == "internal_group"
    assert not (home / "launchd" / "com.alice.me.pull.plist").exists()   # 拉取并进了 serve
    for kind in ("serve",):
        p = plistlib.loads((home / "launchd" / f"com.alice.me.{kind}.plist").read_bytes())
        assert p["Label"] == f"com.alice.me.{kind}"
        assert p["ProgramArguments"][-3:] == ["--user", "alice", kind]
        assert p["ProgramArguments"][0] == str(tmp_path / ".venv" / "bin" / "python")
        assert p["WorkingDirectory"] == str(tmp_path)
        # 日志不能放在「文稿」下：系统会拦 launchd 打开，服务起不来（退出码 78）
        log = str(Path.home() / "Library" / "Logs" / "me" / f"alice-{kind}.log")
        assert p["StandardOutPath"] == p["StandardErrorPath"] == log
    serve = plistlib.loads((home / "launchd" / "com.alice.me.serve.plist").read_bytes())
    assert serve["KeepAlive"] is True and "StartInterval" not in serve


def test_second_user_gets_next_free_port(tmp_path, monkeypatch):
    monkeypatch.setattr(onboard, "_taken", lambda p: p == 8767)
    assert onboard.init(tmp_path, "alice", "爱丽丝")["port"] == 8766
    assert onboard.init(tmp_path, "bob", "鲍勃", guest=True)["port"] == 8768
    assert config.load("bob", root=tmp_path).guest and not config.load("alice", root=tmp_path).guest


def test_port_follows_max(tmp_path):
    onboard.init(tmp_path, "alice", "爱丽丝")
    cfgp = tmp_path / "users" / "alice" / "config.toml"
    cfgp.write_text(cfgp.read_text(encoding="utf-8").replace("port = 8766", "port = 8790"), encoding="utf-8")
    (tmp_path / "users" / "broken").mkdir()                     # 没有 config.toml 的目录不影响
    assert onboard.init(tmp_path, "bob", "鲍勃")["port"] == 8791


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "a b", "中文"])
def test_bad_user(tmp_path, bad):
    r = onboard.init(tmp_path, bad, "x")
    assert r["ok"] is False and "用户名" in r["error"]


def test_duplicate_user(tmp_path):
    onboard.init(tmp_path, "alice", "爱丽丝")
    r = onboard.init(tmp_path, "alice", "爱丽丝")
    assert r["ok"] is False and "已经有了" in r["error"]


def test_quotes_in_name_are_safe(tmp_path):
    onboard.init(tmp_path, "alice", '爱"丽\\丝', at_me=('@爱"丽',), creds_files=('~/x "y".env',))
    raw = tomllib.loads((tmp_path / "users" / "alice" / "config.toml").read_text(encoding="utf-8"))
    assert raw["me"] == '爱"丽\\丝' and raw["at_me"] == ['@爱"丽'] and raw["creds_files"] == ['~/x "y".env']


# ---------- observe ----------
from core import store  # noqa: E402


class RangeConn:
    name = "wecom"

    def __init__(self, fail_at=()):
        self.windows, self.fail_at = [], set(fail_at)

    def pull_range(self, con, begin, end, log):
        self.windows.append((begin, end))
        if (begin, end) in self.fail_at:
            raise RuntimeError("boom")
        store.insert_message(con, {"key": f"k{begin}", "source": "wecom", "channel": "internal_direct", "conv": "c",
                                   "msg_time": begin, "content": "x", "inbound": 1}, processed=1)
        return []


class NoRange:
    name = "meetings"


NOW = 1_800_000_000
START = NOW - 4 * 3600 - 600          # 最近 4 小时 + 10 分钟留给正常的 pull
W = 6 * 3600


def test_observe_windows_contiguous(cfg, con):
    c, sleeps = RangeConn(), []
    r = onboard.observe(cfg, {"wecom": c, "meetings": NoRange()}, days=3, now=NOW, sleep=sleeps.append,
                        log=lambda s: None, con=con)
    assert r == {"windows": 12, "errors": []}
    assert c.windows[0][1] == START and c.windows[-1][0] == NOW - 3 * 86400
    for (b1, e1), (b2, e2) in zip(c.windows[:-1], c.windows[1:]):
        assert e1 - b1 == W and e2 == b1                   # 首尾相接，没有缺口
    assert sleeps == [1] * 11
    assert store.meta_get(con, "observe:until") == str(NOW - 3 * 86400)
    assert {r["processed"] for r in con.execute("select processed from messages")} == {1}
    assert onboard.observe(cfg, {"wecom": c}, days=3, now=NOW, sleep=sleeps.append, log=lambda s: None,
                           con=con)["windows"] == 0


def test_observe_resumes_after_interrupt(cfg, con):
    c = RangeConn()
    calls = []

    def sleep(s):
        calls.append(s)
        if len(calls) == 3:
            raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        onboard.observe(cfg, {"wecom": c}, days=2, now=NOW, sleep=sleep, log=lambda s: None, con=con)
    done = list(c.windows)
    assert len(done) == 3
    r = onboard.observe(cfg, {"wecom": c}, days=2, now=NOW, sleep=lambda s: None, log=lambda s: None, con=con)
    assert r["windows"] == 5
    assert c.windows[3][1] == done[-1][0]                  # 从断点接着拉，前面的不重拉
    assert len(set(c.windows)) == 8


def test_observe_window_error_recorded(cfg, con):
    w2 = (START - 2 * W, START - W)
    c = RangeConn(fail_at=[w2])
    r = onboard.observe(cfg, {"wecom": c}, days=1, now=NOW, sleep=lambda s: None, log=lambda s: None, con=con)
    assert r["windows"] == 4 and len(r["errors"]) == 1 and "boom" in r["errors"][0]
    assert json.loads(store.meta_get(con, "observe:failed")) == [list(w2)]
    c.fail_at = set()
    r = onboard.observe(cfg, {"wecom": c}, days=1, now=NOW, sleep=lambda s: None, log=lambda s: None, con=con,
                        retry=True)
    assert r == {"windows": 1, "errors": []} and c.windows[-1] == w2
    assert json.loads(store.meta_get(con, "observe:failed")) == []


def test_observe_without_range_source(cfg, con):
    r = onboard.observe(cfg, {"meetings": NoRange()}, days=1, now=NOW, sleep=lambda s: None, log=lambda s: None, con=con)
    assert r == {"windows": 0, "errors": ["没有能回拉历史的来源"]}
    assert store.meta_get(con, "observe:until") is None


def test_observe_leaves_recent_for_pull(cfg, con):
    from core.connectors.wecom import Wecom
    times = [NOW - 3600, NOW - 20 * 3600]

    def http(method, url, headers, body=None, timeout=30):
        a = body["args"]
        recs = [{"from": "张三", "to": "爱丽丝", "msg_time": t, "msg_type": "text", "content": f"m{t}"}
                for t in times if body["id"] == 61 and a["msg_time_begin"] <= t <= a["msg_time_end"]]
        return json.dumps({"data": {"result": {"data": {"chat_records": recs}}}})
    w = Wecom(cfg, http=http)
    onboard.observe(cfg, {"wecom": w}, days=1, now=NOW, sleep=lambda s: None, log=lambda s: None, con=con)
    got = {r["msg_time"]: r["processed"] for r in con.execute("select msg_time, processed from messages")}
    assert got == {NOW - 20 * 3600: 1}
    w.pull(con, now=NOW, log=lambda *a: None)
    got = {r["msg_time"]: r["processed"] for r in con.execute("select msg_time, processed from messages")}
    assert got == {NOW - 20 * 3600: 1, NOW - 3600: 0}             # 最近 1 小时的仍然进分拣


def test_observe_needs_key(cfg, con, tmp_path):
    cfg.creds_files = [str(tmp_path / "none.env")]
    c = RangeConn()
    r = onboard.observe(cfg, {"wecom": c}, days=1, now=NOW, sleep=lambda s: None, log=lambda s: None, con=con)
    assert r["windows"] == 0 and "BFF_KEY" in r["errors"][0] and c.windows == []
    assert store.meta_get(con, "observe:until") is None


class AllFail(RangeConn):
    def pull_range(self, con, begin, end, log):
        self.windows.append((begin, end))
        return ["#61: net"]


def test_observe_stop_counts_only_successes(cfg, con):
    class FailAfter3(RangeConn):
        def pull_range(self, con, begin, end, log):
            self.windows.append((begin, end))
            return [] if len(self.windows) <= 3 else ["#61: net"]
    r = onboard.observe(cfg, {"wecom": FailAfter3()}, days=10, now=NOW, sleep=lambda s: None, log=lambda s: None,
                        con=con)
    assert r["windows"] == 3 and r["stopped"] is True
    assert store.meta_get(con, "observe:until") == str(START - 3 * W)


def test_observe_stops_after_five_failures(cfg, con):
    onboard.observe(cfg, {"wecom": RangeConn()}, days=1, now=NOW, sleep=lambda s: None, log=lambda s: None, con=con)
    until = store.meta_get(con, "observe:until")
    f, sleeps = AllFail(), []
    r = onboard.observe(cfg, {"wecom": f}, days=10, now=NOW, sleep=sleeps.append, log=lambda s: None, con=con)
    assert len(f.windows) == 5 and r["windows"] == 0 and r.get("stopped") is True
    assert f.windows[0][1] == int(until)
    assert store.meta_get(con, "observe:until") == until             # 断点没推进
    assert json.loads(store.meta_get(con, "observe:failed") or "[]") == []
    assert sleeps == []                                               # 失败之间不睡


def test_sleep_only_between_successes(cfg, con):
    w = (START - 2 * W, START - W)
    c, sleeps = RangeConn(fail_at=[w]), []
    onboard.observe(cfg, {"wecom": c}, days=1, now=NOW, sleep=sleeps.append, log=lambda s: None, con=con)
    assert len(c.windows) == 4 and sleeps == [1, 1]         # 1 成 2 败 3 成 4 成：成功之后才睡，失败后紧接着拉下一个


# ---------- init 补强 ----------
def _tpl(tmp_path, keep, extra=None):
    import core.onboard as ob
    bad = tmp_path / "tpl"
    bad.mkdir()
    for f in keep:
        (bad / f).write_text((ob.TEMPLATES / f).read_text(encoding="utf-8"), encoding="utf-8")
    for f, t in (extra or {}).items():
        (bad / f).write_text(t, encoding="utf-8")
    return bad


def test_init_failure_leaves_nothing(tmp_path, monkeypatch):
    import core.onboard as ob
    monkeypatch.setattr(ob, "PLIST_MODE", {**ob.PLIST_MODE, "x/y": ""})    # 写到最后一个文件时出错
    r = onboard.init(tmp_path, "alice", "爱丽丝")
    assert r["ok"] is False
    assert list((tmp_path / "users").iterdir()) == []


def test_init_bad_template_toml(tmp_path, monkeypatch):
    import core.onboard as ob
    monkeypatch.setattr(ob, "TEMPLATES", _tpl(tmp_path, ("profile.md", "launchd.plist"),
                                              {"config.toml": "me = {me}\nport = = 1\n"}))
    r = onboard.init(tmp_path, "alice", "爱丽丝")
    assert r["ok"] is False and not (tmp_path / "users" / "alice").exists()


def test_init_limits(tmp_path):
    assert onboard.init(tmp_path, "a" * 33, "x")["ok"] is False
    assert onboard.init(tmp_path, "a" * 32, "x")["ok"] is True
    assert onboard.init(tmp_path, "bob", "爱\n丽丝")["ok"] is False
    assert onboard.init(tmp_path, "bob", "爱\r丽丝")["ok"] is False


def test_fill_is_single_pass(tmp_path):
    onboard.init(tmp_path, "alice", "{port}{user}")
    raw = tomllib.loads((tmp_path / "users" / "alice" / "config.toml").read_text(encoding="utf-8"))
    assert raw["me"] == "{port}{user}"
    assert (tmp_path / "users" / "alice" / "profile.md").read_text(encoding="utf-8").startswith("# {port}{user}\n")


# ---------- bootstrap ----------
from core import cards, proposals  # noqa: E402
from tests.helpers import add_msg, add_team_card  # noqa: E402


def seed_pairs(con, n=4):
    for i in range(n):
        conv = f"p:internal_direct:同事{i}"
        add_msg(con, conv=conv, sender=f"同事{i}", content=f"ERP 权限怎么开？电话 1381234567{i}", t=1000 + 10 * i)
        add_msg(con, conv=conv, sender="爱丽丝", content=f"在系统设置里开，第{i}步", t=1001 + 10 * i, inbound=0)
    add_msg(con, conv="p:internal_direct:孤", sender="爱丽丝", content="我先说的", t=5000, inbound=0)   # 前面没有对方的话


def test_pairs_masked_and_ordered(cfg, con):
    seed_pairs(con)
    ps = onboard.pairs(con, cfg)
    assert len(ps) == 4 and ps[0]["t"] > ps[-1]["t"]
    assert ps[0]["who"] == "同事3" and ps[0]["a"] == "在系统设置里开，第3步"
    assert all("13812345" not in p["q"] for p in ps)
    assert onboard.pairs(con, cfg, limit=2)[1]["who"] == "同事2"


class Seq:
    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def __call__(self, prompt, system, schema, **kw):
        self.calls.append({"prompt": prompt, "schema": schema})
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


PROFILE = {"duty": "负责 ERP 权限", "style": ["简短"], "redlines": ["别承诺日期"]}
CARDS = {"cards": [{"name": "erp-permission", "title": "开权限", "when": "问权限", "how": "去设置", "rules": [],
                    "item_ids": ["0", "1", "2"]},
                   {"name": "too-few", "title": "少", "when": "w", "how": "h", "rules": [], "item_ids": ["3"]},
                   {"name": "Bad Name", "title": "坏", "when": "w", "how": "h", "rules": [], "item_ids": ["0", "1", "2"]}]}


def test_bootstrap_profile_cards_inherit(cfg, con, team_dir):
    seed_pairs(con)
    add_team_card(team_dir, "sys-howto", title="系统怎么用")
    llm = Seq(PROFILE, CARDS, {"names": ["sys-howto", "nope"]})
    r = onboard.bootstrap(con, cfg, llm, 2000, lambda s: None)
    assert r == {"profile": True, "cards": 1, "inherit": 1}
    draft = (cfg.home / "profile.draft.md").read_text(encoding="utf-8")
    assert draft.startswith("# 爱丽丝\n") and "负责 ERP 权限" in draft and "- 别承诺日期" in draft and "## 说话方式" in draft
    assert not (cfg.home / "profile.md").exists()
    ps = {p["kind"]: p for p in proposals.list_open(con)}
    card = ps["card"]["body"]
    assert card["name"] == "erp-permission" and card["item_ids"] == [] and card["examples"][0].startswith("问：")
    assert "13812345" not in "".join(card["examples"])
    inh = ps["inherit"]
    assert inh["card"] == "sys-howto" and inh["title"] == "用团队的「系统怎么用」技能" and inh["body"] == {"name": "sys-howto"}
    assert "系统怎么用" in llm.calls[2]["prompt"]
    # 接受 inherit：个人目录里多出这个技能，等级 0
    assert proposals.accept(con, cfg, cards.load_for(cfg)[0], inh["id"]) == {"ok": True}
    mine = cards.load_all(cfg.cards_dir)["sys-howto"]
    assert mine.team is False


def test_bootstrap_no_team_skips_third_call_and_survives_llm_error(cfg, con):
    seed_pairs(con)
    llm = Seq(RuntimeError("down"), CARDS)
    r = onboard.bootstrap(con, cfg, llm, 2000, lambda s: None)
    assert r == {"profile": False, "cards": 1, "inherit": 0} and len(llm.calls) == 2
    assert not (cfg.home / "profile.draft.md").exists()


def test_bootstrap_without_history(cfg, con):
    llm = Seq()
    assert onboard.bootstrap(con, cfg, llm, 2000, lambda s: None) == {"profile": False, "cards": 0, "inherit": 0}
    assert llm.calls == []


def test_accept_inherit_when_team_card_gone(cfg, con, team_dir):
    pid = proposals.add(con, "inherit", "gone", "用团队的「x」技能", {"name": "gone"}, key="gone")
    assert proposals.accept(con, cfg, cards.load_for(cfg)[0], pid) == {"ok": False, "error": "团队里已经没有这个技能了"}
    assert proposals.list_open(con)[0]["id"] == pid



def test_bootstrap_card_has_examples_n(cfg, con):
    seed_pairs(con)
    onboard.bootstrap(con, cfg, Seq(PROFILE, CARDS), 2000, lambda s: None)
    card = {p["kind"]: p for p in proposals.list_open(con)}["card"]["body"]
    assert card["examples_n"] == 3


def test_plist_has_home(tmp_path):
    from pathlib import Path
    assert onboard.init(tmp_path, "alice", "爱丽丝")["ok"]
    for kind in ("serve",):
        p = plistlib.loads((tmp_path / "users" / "alice" / "launchd" / f"com.alice.me.{kind}.plist").read_bytes())
        assert p["EnvironmentVariables"]["HOME"] == str(Path.home())
        assert p["EnvironmentVariables"]["PATH"].startswith("/opt/homebrew/bin")


def test_gitignore_covers_lock_and_profile_draft():
    from pathlib import Path
    lines = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "users/*/cards/.cards.lock" in lines and "users/*/profile.draft.md" in lines
