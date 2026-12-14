import pytest

from core import toolspec

ONES = ["Bash(ickey-ops-cli ones message *)=read", "Bash(ickey-ops-cli ones message * *)=internal",
        "Bash(ickey-ops-cli ones transition * * **)=internal", "Bash(ickey-ops-cli ones list **)=read",
        "mcp__digital-buyer__db_get_ticket=read", "mcp__digital-buyer__db_answer_ask=external"]


def tools():
    return toolspec.parse_tools(ONES)


def test_parse_ok_and_servers():
    t = tools()
    assert t[0] == ("Bash(ickey-ops-cli ones message *)", 0)
    assert t[-1] == ("mcp__digital-buyer__db_answer_ask", 2)
    assert toolspec.servers(t) == ["digital-buyer"]
    assert toolspec.has_bash(t)


@pytest.mark.parametrize("bad", ["Bash(ls)", "Bash(**)=read", "Bash(a ** b)=read", "Read=read",
                                 "mcp__x=read", "mcp__a__b=write"])
def test_parse_bad(bad):
    with pytest.raises(ValueError):
        toolspec.parse_tools([bad])


def test_bash_word_count_decides_risk():
    t = tools()
    assert toolspec.classify(t, "Bash", {"command": "ickey-ops-cli ones message 123"})[0] == 0
    risk, key, _ = toolspec.classify(t, "Bash", {"command": "ickey-ops-cli ones message 123 '已处理 #1'",
                                                 "description": "发评论"})
    assert risk == 1 and key == ("Bash", "ickey-ops-cli ones message 123 '已处理 #1'")
    assert toolspec.classify(t, "Bash", {"command": "ickey-ops-cli ones transition 123 '完成' --field a=b"})[0] == 1
    assert toolspec.classify(t, "Bash", {"command": "ickey-ops-cli ones list"})[0] == 0


def test_bash_must_be_canonical_and_plain():
    t = tools()
    r, _, why = toolspec.classify(t, "Bash", {"command": 'ickey-ops-cli ones message 123 "已处理"'})
    assert r is None and "ickey-ops-cli ones message 123 '已处理'" in why   # shlex.join 会给中文加单引号
    assert toolspec.classify(t, "Bash", {"command": "ickey-ops-cli ones message 1; rm -rf ~"})[0] is None
    assert toolspec.classify(t, "Bash", {"command": "ickey-ops-cli ones message 'x"})[0] is None
    assert toolspec.classify(t, "Bash", {"command": "ickey-ops-cli ones list", "run_in_background": True})[0] is None
    assert toolspec.classify(t, "Bash", {"command": "rm x"})[0] is None


def test_mcp_exact_and_key_order_free():
    t = tools()
    r1, k1, _ = toolspec.classify(t, "mcp__digital-buyer__db_answer_ask", {"ask_id": 1, "ticket_id": 2, "answer": "好"})
    r2, k2, _ = toolspec.classify(t, "mcp__digital-buyer__db_answer_ask", {"ticket_id": 2, "answer": "好", "ask_id": 1})
    assert r1 == 2 and k1 == k2
    assert toolspec.classify(t, "mcp__digital-buyer__db_wake_ticket", {"id": 1})[0] is None
    assert toolspec.classify(t, "mcp__digital-buyer__db_get_ticket", "x")[0] is None


@pytest.mark.parametrize("cmd", [
    "ickey-ops-cli ones message 123 \r", "ickey-ops-cli ones message 123\r", "ickey-ops-cli ones message 123\n",
    " ickey-ops-cli ones list", "ickey-ops-cli ones list ", "ickey-ops-cli ones list $(id)",
    "ickey-ops-cli ones list `id`", "ickey-ops-cli ones list | sh", "ickey-ops-cli ones list && rm x",
    "", "ickey-ops-cli ones list " + "a" * 8000])
def test_bash_rejected(cmd):
    assert toolspec.classify(tools(), "Bash", {"command": cmd})[0] is None


def test_star_does_not_match_option():
    assert toolspec.classify(tools(), "Bash", {"command": "ickey-ops-cli ones message --format=json"})[0] is None


def test_highest_risk_wins():
    t = toolspec.parse_tools(ONES + ["Bash(ickey-ops-cli ones **)=external"])
    assert toolspec.classify(t, "Bash", {"command": "ickey-ops-cli ones message 1"})[0] == 2


@pytest.mark.parametrize("bad", ["mcp__a__=read", "mcp__a b__c=read", "mcp__a__b__c=read", "mcp___a__b=read"])
def test_parse_bad_mcp(bad):
    with pytest.raises(ValueError):
        toolspec.parse_tools([bad])


def test_bash_template_not_a_tool_name():
    assert toolspec.classify(tools(), "Bash(ickey-ops-cli ones list **)", {})[0] is None


@pytest.mark.parametrize("bad", ["x", None])
def test_parse_not_list(bad):
    with pytest.raises(ValueError):
        toolspec.parse_tools(bad)


def test_option_word_reason_hint():
    why = toolspec.classify(tools(), "Bash", {"command": "ickey-ops-cli ones message --format=json"})[2]
    assert "不能以 - 开头" in why
    assert "没写可以用" in toolspec.classify(tools(), "Bash", {"command": "rm -rf x"})[2]
