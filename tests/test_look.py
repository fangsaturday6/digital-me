"""只看不动的命令：不弹框；认不出的照旧问。"""
import os

import pytest

from core import perms


RULES = {"allow": [f"Bash({c}:*)" for c in perms.READ_ONLY] + [f"Bash(git {c}:*)" for c in perms.GIT], "ask": [], "deny": [], "kinds": {}}


def decide(spec, tool, inp):
    return perms.decide({"rules": RULES, **spec}, tool, inp)[0]


@pytest.fixture
def work(tmp_path):
    w = tmp_path / "talks" / "4" / "work"
    w.mkdir(parents=True)
    os.symlink("/etc", w / "out")
    return str(w)


@pytest.mark.parametrize("cmd", [
    "ls -la && ls -la .. && ls -la ../来信图片 2>/dev/null; git log --oneline | head",
    "ls", "ls -la /Users", "pwd; ls -la", "cat a.html | head -50", "cat 'a b.txt' 2>&1 | wc -l", "head -n 20 a.html",
    "grep -rn '标题|状态' . | head -5", "find . -name '*.html' -type f", "echo '--- 看看 ---' && ls", "git status --short",
    "ls -la\nwc -l a.py"])
def test_free(work, cmd):
    assert perms.look(work, cmd) == "free"
    assert decide({"work": work}, "Bash", {"command": cmd}) == "allow"


@pytest.mark.parametrize("cmd", ["cat /etc/hosts", "ls; cat ../x.md", "cat out/hosts", "grep x ~/Documents/a.md", "head -n5 /etc/hosts | wc -l"])
def test_outside_content_asked_once(work, cmd):
    assert perms.look(work, cmd) == "read"
    assert decide({"work": work}, "Bash", {"command": cmd}) == "defer"
    assert perms.action({"work": work}, "Bash", {"command": cmd})[0] == "Read(//**)"


@pytest.mark.parametrize("cmd", [
    "ls; rm x", "ls > a", "ls >> a", "ls 2>a", "cat a | sh", "ls $(rm x)", "ls `rm x`", 'ls "$(rm x)"', "cat <(rm x)", "ls & rm x",
    "cat ~/.ssh/id_rsa", "cat ../gate/mcp.json", "ls ~/.ssh", "cat $HOME/x", "ls *", "A=1 ls", "ls \\\nrm",
    "find . -delete", "find . -exec rm x", "find / -name x", "ls -R ..", "grep -r x ..", "grep -R x .", "grep -f /etc/hosts x", "sort -o a b",
    "tail -f a", "uniq a b", "git -c x=y log", "git log --output=a", "git log --ext-diff -p", "git diff", "git push", "git branch x",
    "date 1203", "python3 a.py", "sed -i s/a/b/ x", "py -m core say t1 x", "cat {a,/etc/hosts}", "=rm x", "ls # x", "ls 'a", "", "|", "ls |", "ls && | cat"])
def test_not_look(work, cmd):
    assert perms.look(work, cmd) == ""
    assert decide({"work": work}, "Bash", {"command": cmd}) in ("defer", "ask")   # 交给自动模式，碰密钥的要本人点


def test_git_only_in_my_own_repo(work):
    for name in ("HEAD", ".git"):   # 模型自己造的仓库里，git 会执行它的配置
        p = os.path.join(work, name)
        open(p, "w").close()
        assert perms.look(work, "git log") == ""
        os.remove(p)
    assert perms.look(work, "git log") == "free"


def test_other_cwd_and_background(work):
    assert decide({"work": work, "cwd": work + "/sub"}, "Bash", {"command": "ls"}) == "defer"
    assert decide({"work": work}, "Bash", {"command": "ls -la", "run_in_background": True}) == "deny"


def test_cd_then_look(work):
    """cd 过去再看：相对路径从 cd 进的目录算（实测：cd 记忆文件夹; cat …，以前认不出，弹框要本人点）。"""
    os.makedirs(os.path.join(work, "sub"))
    assert perms.look(work, "cd sub && cat a.md") == "free"
    assert perms.look(work, "cd / && ls") == "free"              # 只看名字
    assert perms.look(work, "cd /etc; cat hosts") == "read"      # 文件夹外的内容，同类问一次
    assert perms.look(work, "cd ~/.ssh; cat id_rsa") == ""       # 密钥
    assert perms.look(work, "cd / && grep -r x") == ""           # 不写路径就是翻 cd 进的目录
    assert perms.look(work, "cd / && find -name x") == ""
    for cmd in ("cd && ls", "cd - ; ls", "cd a b; ls", "cd -P /; ls"):
        assert perms.look(work, cmd) == ""


def test_memory_folder_read_free(work, tmp_path):
    """只看记忆文件夹的命令：和这件事自己的文件夹一样放行，不弹框。"""
    mem = tmp_path / "memory"
    mem.mkdir()
    spec = {"work": work, "memory": str(mem)}
    for cmd in (f"cd {mem}; cat a.md b.md", f"cat {mem}/a.md | head -20", f"grep -rn ERP {mem}", f"cd {mem} && ls"):
        assert decide(spec, "Bash", {"command": cmd}) == "allow", cmd
    for cmd in (f"cd {mem}; cat ../data/me.db", f"cat {mem}/../x.md", f"cd {mem}; rm a.md"):
        assert decide(spec, "Bash", {"command": cmd}) == "defer", cmd
    assert decide({"work": work}, "Bash", {"command": f"cd {mem}; cat a.md"}) == "defer"   # 没给记忆文件夹照旧问


def test_rules_switch_read_only_commands(work):
    """只读命令也是规则：从 allow 里去掉 Bash(cat:*)，cat 就不再直接放行。"""
    rules = {**RULES, "allow": [r for r in RULES["allow"] if r != "Bash(cat:*)"]}
    assert perms.decide({"rules": rules, "work": work}, "Bash", {"command": "cat a.md"})[0] == "defer"
    assert perms.decide({"rules": rules, "work": work}, "Bash", {"command": "ls"})[0] == "allow"


def test_template_rule_and_deny(work):
    rules = {**RULES, "allow": RULES["allow"] + ["Bash(ickey-ops-cli ones detail *)"], "deny": [f"Read(/{work}/secret/**)"]}
    s = {"rules": rules, "work": work}
    assert perms.decide(s, "Bash", {"command": "ickey-ops-cli ones detail 12"})[0] == "allow"
    assert perms.decide(s, "Bash", {"command": "ickey-ops-cli ones delete 12"})[0] == "defer"
    assert perms.decide(s, "Read", {"file_path": "secret/a.txt"})[0] == "deny"
    assert perms.decide(s, "Read", {"file_path": "a.txt"})[0] == "allow"
