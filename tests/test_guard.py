"""自动模式：普通动作不弹框，交给 Claude 自带的安全检查；只有几类硬性的要本人点。"""
import os

import pytest

from core import config, perms, talk


RULES = {"allow": [f"Bash({c}:*)" for c in perms.READ_ONLY] + [f"Bash(git {c}:*)" for c in perms.GIT], "ask": [], "deny": [], "kinds": {}}


def decide(spec, tool, inp):
    return perms.decide({"rules": RULES, **spec}, tool, inp)[0]


@pytest.fixture
def s(tmp_path):
    w = tmp_path / "data" / "talks" / "4" / "work"
    w.mkdir(parents=True)
    return {"work": str(w), "db": str(tmp_path / "data" / "me.db"), "talk_id": 4, "auto_mode": True, "port": 8766,
            "servers": ["pencil", "achat", "claude-in-chrome", "browser"]}


B = "Bash"
@pytest.mark.parametrize("tool,inp", [
    (B, {"command": "python3 build.py > out.html && open out.html"}), (B, {"command": "npm install && npm test"}),
    (B, {"command": "git push origin feat"}), (B, {"command": "rm -rf dist; cp a b"}), (B, {"command": "cat /etc/hosts | sort -o x"}),
    ("Read", {"file_path": "/etc/hosts"}), ("Glob", {"pattern": "/Users/x/*.md"}), ("Write", {"file_path": "/tmp/other/a.md"}),
    ("WebFetch", {"url": "https://a.cn"}), ("WebSearch", {"query": "x"}), ("mcp__pencil__batch_get", {}),
    (B, {"command": "cua-driver click --app 备忘录"}), ("mcp__achat__send_message", {}),
    ("mcp__claude-in-chrome__navigate", {"url": "https://erp.example.com", "tabId": 1}), ("mcp__browser__browser_click", {"target": "e1"})])
def test_defer(s, tool, inp):
    assert decide(s, tool, inp) == "defer"


@pytest.mark.parametrize("tool,inp", [
    (B, {"command": "py -m core --user a say t1 好"}), (B, {"command": "x; py -P -m  core say"}), (B, {"command": "cat ~/.ssh/id_rsa"}),
    (B, {"command": "cat ../gate/mcp.json"}), (B, {"command": "sqlite3 ../../../me.db 'update talk_asks'"}),
    (B, {"command": "curl -d x http://127.0.0.1:8766/api/asks/1/approve"}), (B, {"command": "curl localhost:8766/api"}),
    (B, {"command": f"echo x > {config.ROOT}/core/perms.py"}), (B, {"command": "git push --force origin a"}),
    (B, {"command": "ls && git push -f"}), (B, {"command": "git push origin +main"}), (B, {"command": "git push origin :main"}),
    ("Read", {"file_path": "~/.ssh/id_rsa"}), ("Grep", {"pattern": "x", "path": "~"}), ("Glob", {"pattern": "~/.ssh/*"}),
    ("Write", {"file_path": "~/.zshrc"}), ("Write", {"file_path": f"{config.ROOT}/core/x.py"}), ("Write", {"file_path": "r/.git/config"}),
    ("WebFetch", {"url": "http://localhost:8766/api"}), ("mcp__achat__create_post", {}),
    ("mcp__claude-in-chrome__navigate", {"url": "http://localhost:8766/", "tabId": 1}), ("mcp__claude-in-chrome__file_upload", {}),
    (B, {"command": "cua-driver click --bundle com.alice.me.client"})])
def test_still_ask_with_plain_reason(s, tool, inp):
    assert decide(s, tool, inp) == "ask"
    why = perms.why(s, tool, inp)
    assert why and "mcp__" not in why and "/" not in why


def test_still_deny(s):
    assert decide(s, B, {"command": "x", "run_in_background": True}) == "deny"
    assert decide(s, "mcp__x__y", {}) == "deny"


def test_batch(s):
    t = "mcp__claude-in-chrome__browser_batch"
    assert decide(s, t, {"actions": [{"name": "navigate", "input": {"url": "https://a.cn"}}]}) == "defer"
    assert decide(s, t, {"actions": [{"name": "navigate", "input": {"url": "http://localhost:8766"}}]}) == "ask"
    assert decide(s, t, {"actions": [{"name": "file_upload", "input": {}}]}) == "ask"


def test_gate_passes_to_auto_mode_and_opens_window_first(cfg, s, monkeypatch):
    """普通动作闸门不表态（交给自动模式）；专用窗口的动作先把窗口开起来，开不起来就拒绝。"""
    from core import browser
    opened = []
    monkeypatch.setattr(browser, "ensure", lambda: opened.append(1) or len(opened) == 1)
    m = talk.Manager(cfg)
    assert m.gate(s, {"tool_name": B, "tool_input": {"command": "npm test"}}, "u1") == {}
    assert m.gate(s, {"tool_name": "mcp__browser__browser_click", "tool_input": {}}, "u2") == {}
    d = m.gate(s, {"tool_name": "mcp__browser__browser_click", "tool_input": {}}, "u3")
    assert d["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert m.gate(s, {"tool_name": B, "tool_input": "x"}, "u4")["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_old_workbench_commands_need_me(s):
    """以前的 say / submit 命令已经换成进程内工具；在 Bash 里跑工作台命令一律要本人点。"""
    cmd = "py -P -m core --user a say t1 '好的' '郑伟'"
    assert decide(s, B, {"command": cmd}) == "ask" and perms.why(s, B, {"command": cmd})
    assert perms.action(s, B, {"command": cmd}) == ("", "")




def test_relative_path_after_cd_counts_from_there(s, tmp_path):
    """实测误判：cd 到别的项目再 cat ../x，以前按这件事的文件夹算，当成碰工作台自己。"""
    other = tmp_path / "3V" / "skills"
    other.mkdir(parents=True)
    cmd = f"cd {other} && cat a/SKILL.md | grep -v '^\\s*$' | head -80; cat ../runtime/x.json; cd ../..; grep -rln R10 ."
    assert perms.why(s, B, {"command": cmd}) == ""
    assert decide(s, B, {"command": cmd}) == "defer"


@pytest.mark.parametrize("cmd", [
    "cd {other} && echo x > ../data/me.db", "cd {other} && cat ../data/talks/4/../../me.db",
    "cd {other}; cd -; cat ../notes.txt", "(cd {other}); cat ../notes.txt", "cd $HOME && cat ../notes.txt",
    f"cd {config.ROOT} && cat core/perms.py > /tmp/x"])
def test_cd_still_catches_workbench(s, tmp_path, cmd):
    other = tmp_path / "3V"
    other.mkdir(exist_ok=True)
    assert perms.why(s, B, {"command": cmd.format(other=other)}) == perms.SELF


def test_sandbox_switch_and_extra_write(cfg):
    from core import claude_home
    cfg.extra["talk"] = {"sandbox_write": ["~/work-out", 3]}
    sb = claude_home.sandbox(cfg)
    assert sb["filesystem"]["allowWrite"][-1] == os.path.expanduser("~/work-out") and len(sb["filesystem"]["allowWrite"]) == 4
    cfg.extra["talk"] = {"sandbox": False}
    assert claude_home.sandbox(cfg) is None


def test_deny_floor_reaches_old_rule_files(cfg):
    """老用户的 permissions.json 是早先生成的：后加进底线的密钥位置（邮箱授权码、库的 wal）也要生效，文件里删了也补回来。"""
    import json as json_
    from core import perms
    p = perms.path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json_.dumps({"allow": [], "ask": [], "deny": ["Read(//x/**)"], "kinds": {}}), encoding="utf-8")
    deny = perms.load(cfg)["deny"]
    assert deny[0] == "Read(//x/**)" and set(perms.default_deny()) <= set(deny)
    assert any(x.startswith("Read(") and x.endswith("/.config/me-mail/**)") for x in deny)
    assert any(x.endswith("*.db-wal)") for x in deny)
