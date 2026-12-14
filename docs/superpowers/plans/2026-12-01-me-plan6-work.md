# me 计划 6：让它去办——按卡带工具把待办直接办掉 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 做法卡头里写上工具白名单（`tools:`）之后，这类待办可以交给它办：
- 事项一进来，它在后台用只读工具查资料，拟好计划；
- 本人在页面上点"照这个办"，或者按放权自动执行；
- 执行时，每一次工具调用都要过闸门，只放行计划里的写操作；
- 出错就停下，状态记成"办到一半"，并提醒本人；
- 办的结果按回复的同一套口径记反馈，用来升降放权和沉淀规则。

**Architecture:**
- 新增 `runs` 表：一件活的一次办理占一行，带状态机。
- 执行器用无头 `claude -p` 带工具跑。硬边界是 PreToolUse 钩子 `core/gate_hook.py`，由 `--settings` 注入，不读任何 settings 文件。钩子按卡上的白名单和批准的计划逐次判断。
- 准备和执行都在 `work.run_once` 里串行做，拿 `data/work.lock`。网页进程（serve，launchd 常驻）里有一个后台线程循环调用它，所以不用新增 launchd 任务。
- 卡头新增 4 个字段：`tools`、`hints`、`prepare`、`mode`。

**Tech Stack:** Python 3.11 标准库、pytest、本机 claude CLI。

**设计依据：** DESIGN.md 的 Q27–Q43（2026-12-01 定），以及 Q9 和 Q15。

**前置条件：** 计划 1–5 都已经在 plan1-core 分支上，基线为 459 个测试全部通过。

---

## 12-01 实测得到的事实（写计划前验证过）

| 事实 | 结论 |
|---|---|
| `--permission-prompt-tool` 收到的参数是 `{tool_name, input, tool_use_id}`，回 `{"behavior":"allow","updatedInput":…}` 或 `{"behavior":"deny","message":…}` | 能用，**但** `echo` 这类 claude 自己判为"安全"的 Bash 命令根本不会来问它，所以**不能拿它当边界** |
| PreToolUse 钩子（`--settings '{"hooks":{"PreToolUse":[{"matcher":"*",…}]}}'`，配合 `--setting-sources ""`） | 每次调用都会触发，Bash 和只读 MCP 工具都一样。stdin 收到 `tool_name`、`tool_input`、`tool_use_id`、`cwd` 等字段；stdout 回 `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"/"deny","permissionDecisionReason":…}}`。被拒绝时模型会停下，并说明是被闸门拦下的 |
| `--tools ""` | 只关内置工具，`--mcp-config` 里的 MCP 工具照样能用 |
| `--permission-prompts none` | 其余会弹确认的调用一律拒绝 |
| ONES 命令 | `ickey-ops-cli ones message <id>` 是读，`ones message <id> <评论>` 是写；`ones transition <id>` 是读，`ones transition <id> <流转名> [--field …]` 是写。读写的命令前缀相同，所以模板要能按**词数**区分 |
| digital-buyer MCP | 配在 `~/.claude.json` 的 `mcpServers.digital-buyer`（stdio）。`db_answer_ask(ticket_id, ask_id, answer, by)` 是写；`db_get_ticket`、`db_list_asks`、`db_rules` 是读 |
| ickey-ops-cli 位置 | `~/.local/bin`，launchd 的 PATH 里没有它，所以用配置里的 `[work] extra_path` 补上 |

## 默认取值

| 项 | 取值 |
|---|---|
| 卡头 `tools` | 每条写成 `<工具>=<read/internal/external>`。工具是 MCP 全名，或者 `Bash(命令模板)`：模板按空格切成词，`*` 匹配正好一个词，`**` 只能放在最后、匹配剩下任意个词。一次调用命中多条时取风险最高的；一条都不命中就不许调 |
| Bash 命令写法 | 必须等于 `shlex.join(shlex.split(cmd))`，也就是标准引号形式。这样没有管道、变量、通配符这些 shell 花样。不合格就拒绝，并把标准写法告诉模型，让它照着改 |
| 卡头 `hints` | 未分类事项的 hint 和这里的某一项相等时，直接挂到这张卡上（采购数字人的问题用这个） |
| 卡头 `prepare` | `auto`（默认，事项一进来就准备）或 `manual`（点了"让它去办"才准备） |
| 卡头 `mode` | `headless`（默认，后台无头执行）或 `session`（开 Claude Code 会话，本人看着办，不需要 tools） |
| 能办的事项 | 只办 kind=todo、status=open、archived=0 的事项，卡上要有 tools，并且 mode=headless |
| 状态机 | want → preparing → ready → queued → running → done / half；旁支有 failed（没拟出来）、rejected（本人不让办）、stale（事项先被关掉了） |
| 一次办一件 | `data/work.lock` 加 flock；后台线程有活就接着办，没活就每 60 秒看一次，批准时立即唤醒 |
| 单件时限 | `claude -p` 最多跑 600 秒；超过 15 分钟还停在 preparing 或 running 的，算中断 |
| 模型、预算 | `[work] model`，默认 sonnet；`[work] max_budget_usd`，默认 2 |
| 自动执行 | 拟好后，用 `gate.decide(卡等级, 计划里写操作的最高风险, ask, allow_auto)` 判断：结果为 auto 就直接排队执行。external 永远不会自动，这样就实现了 Q35"采购员最高只到拟好点一下" |
| 反馈 | 照办成功且计划没改记 adopted，改过记 edited（before/after 是步骤文字）；不让办记 rejected；自动办完后点"做错了"记 corrected，沿用 finish(wrong)；办到一半记 failed，failed 不在 COUNTED 里，只作为沉淀的原料。计划没办成、本人自己点"我办完了"的，记 bypassed |
| 存什么 | 计划原样存（写操作的参数必须一字不差）；summary、findings、undo、ask、error 和每次调用的参数打码后再存；保留 90 天，到期连同 `data/runs/<id>/` 一起删 |
| 提醒 | 只在 half 时提醒，key 为 `half:<run_id>` |

## 文件结构

```
core/toolspec.py        新：解析 tools 白名单、判断一次调用的风险、Bash 标准写法
core/gate_hook.py       新：PreToolUse 钩子（闸门）
core/executor.py        新：拼 claude 命令、隔离、跑、读闸门记录
core/work.py            新：准备 / 批准 / 驳回 / 执行 / 清理 / run_once / Worker / 开会话
core/cards.py           改：Card 加 tools、hints、prepare、mode
core/store.py           改：runs 表、get_run
core/distill.py         改：failed 也作为沉淀原料
core/actions.py         改：finish 时，计划没办成就记 bypassed
core/web.py             改：items 带 run；/api/runs/<id>；prepare、session、approve、reject 接口；/api/cards 带 tools；serve 时启动 Worker
core/__main__.py        改：work、runs、prepare、approve 命令；serve 时启动 Worker
core/webui/index.html   改：待办卡上一行结论；dlg-plan、dlg-run；做法卡显示工具
users/alice/cards/buyer-answer.md、ones-update.md   新：起步卡
users/alice/config.toml   改：[work]
tests/test_toolspec.py test_gate_hook.py test_executor.py test_work.py（新）；test_cards/test_store/test_distill/test_actions/test_web 追加
tests/test_executor_real.py   新：真实 claude 联调，设了 ME_REAL=1 才跑
```

**约定（和前几份计划相同）：**
- 每个任务先写测试，再写实现。
- 提交一律用 `git commit -- <路径>`，并且串行提交，不碰别人暂存区里的东西。
- 页面上不出现网址和原始报错。
- 不在真实数据上执行写操作；真机验证是 Task 11，由控制者在本人同意之后做。

---

### Task 1: 工具白名单 toolspec

**Files:**
- Create: `core/toolspec.py`
- Test: `tests/test_toolspec.py`

- [ ] **Step 1: 写失败的测试**

```python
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
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `.venv/bin/python -m pytest tests/test_toolspec.py -q`
Expected: FAIL（`ModuleNotFoundError: core.toolspec`）

- [ ] **Step 3: 写实现**

```python
"""做法卡头里的 tools: 白名单（DESIGN Q36、Q39）。

每条写成 <工具>=<风险>，风险是 read（只读）/ internal（内部可撤回）/ external（对外或不可撤回）。工具两种写法：
- MCP 工具全名：mcp__digital-buyer__db_get_ticket
- Bash(命令模板)：按空格切词逐个比，* 匹配正好一个词，** 只能放最后、匹配剩下任意个词
一次调用同时命中几条时取风险最高的；一条都不命中就不许调。
Bash 命令必须写成标准引号形式（shlex.join 的结果），这样不会有管道、变量、通配符这类 shell 花样。"""
import json
import re
import shlex

RISKS = {"read": 0, "internal": 1, "external": 2}   # 和 connectors.base 的 RISK_READ/INTERNAL/EXTERNAL 一致
MCP_RE = re.compile(r"mcp__[A-Za-z0-9_-]+?__[A-Za-z0-9_-]+")
BASH_RE = re.compile(r"Bash\((.+)\)")
BASH_KEYS = {"command", "description", "timeout"}


def parse_tools(entries):
    """卡头 tools 列表 → [(模板, 风险数字)]。写错了抛 ValueError（文案给本人看）。"""
    out = []
    for i, e in enumerate(entries, 1):
        pat, sep, risk = str(e).rpartition("=")
        pat, risk = pat.strip(), risk.strip()
        if not sep or risk not in RISKS:
            raise ValueError(f"tools 第 {i} 条要写成 工具=read/internal/external")
        m = BASH_RE.fullmatch(pat)
        if m:
            words = m.group(1).split()
            if not words or words[0] in ("*", "**") or "**" in words[:-1]:
                raise ValueError(f"tools 第 {i} 条的命令模板写错了")
        elif not MCP_RE.fullmatch(pat):
            raise ValueError(f"tools 第 {i} 条只能是 MCP 工具全名或 Bash(命令模板)")
        out.append((pat, RISKS[risk]))
    return out


def servers(tools):
    """白名单里用到的 MCP 服务名。"""
    return sorted({p[5:].split("__", 1)[0] for p, _ in tools if p.startswith("mcp__")})


def has_bash(tools):
    return any(p.startswith("Bash(") for p, _ in tools)


def canonical(command):
    """命令的标准引号写法；引号没配对返回 None。"""
    try:
        return shlex.join(shlex.split(command))
    except ValueError:
        return None


def _match(words, argv):
    for i, w in enumerate(words):
        if w == "**":
            return True
        if i >= len(argv) or (w != "*" and w != argv[i]):
            return False
    return len(argv) == len(words)


def classify(tools, name, inp):
    """一次调用 → (风险, 比对用的键, 不许调的原因)。风险为 None 表示不许调。"""
    if not isinstance(inp, dict):
        return None, None, "参数格式不对"
    if name == "Bash":
        cmd = inp.get("command")
        if not isinstance(cmd, str) or set(inp) - BASH_KEYS:
            return None, None, "Bash 只能带 command"
        canon = canonical(cmd)
        if canon is None:
            return None, None, "命令的引号没配对"
        if cmd.strip() != canon:
            return None, None, f"命令要写成标准引号形式：{canon}"
        argv = shlex.split(canon)
        risks = [r for p, r in tools if p.startswith("Bash(") and _match(BASH_RE.fullmatch(p).group(1).split(), argv)]
        key = ("Bash", canon)
    else:
        risks = [r for p, r in tools if p == name]
        key = (name, json.dumps(inp, sort_keys=True, ensure_ascii=False))
    if not risks:
        return None, None, "这张卡没写可以用这个工具"
    return max(risks), key, ""
```

- [ ] **Step 4: 跑测试，确认通过**

Run: `.venv/bin/python -m pytest tests/test_toolspec.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add core/toolspec.py tests/test_toolspec.py
git commit -m "feat: 做法卡工具白名单的解析和判断" -- core/toolspec.py tests/test_toolspec.py
```

---

### Task 2: 卡头新字段

**Files:**
- Modify: `core/cards.py`（Card dataclass、parse）
- Test: `tests/test_cards.py`（追加）

- [ ] **Step 1: 写失败的测试**（追加到 tests/test_cards.py 末尾）

```python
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
```

（如果 tests/test_cards.py 顶部还没有 `import pytest`，补上。）

- [ ] **Step 2: 跑测试，确认失败**

Run: `.venv/bin/python -m pytest tests/test_cards.py -q`
Expected: FAIL（`Card` 没有 `hints` 属性）

- [ ] **Step 3: 写实现**

在 core/cards.py 顶部的 import 里加：

```python
from . import toolspec
```

Card dataclass 在 `team: bool = False` 那一行后面加：

```python
    tools: list = field(default_factory=list)    # [(模板, 风险)]，见 toolspec；空 = 不能"让它去办"
    hints: list = field(default_factory=list)    # 未分类事项的 hint 等于其中一项时直接挂到这张卡
    prepare: str = "auto"                        # auto：事项进来就准备；manual：点了"让它去办"才准备
    mode: str = "headless"                       # headless：后台带工具办；session：开 Claude Code 会话本人看着办
```

parse() 里把最后的 `return Card(...)` 换成：

```python
    def as_list(key):
        v = meta.get(key, [])
        return v if isinstance(v, list) else ([v] if v else [])

    try:
        tools = toolspec.parse_tools(as_list("tools"))
    except ValueError as e:
        raise ValueError(f"{where}：{e}")
    prepare = meta.get("prepare") or "auto"
    if prepare not in ("auto", "manual"):
        raise ValueError(f"{where}：prepare 只能是 auto 或 manual")
    mode = meta.get("mode") or "headless"
    if mode not in ("headless", "session"):
        raise ValueError(f"{where}：mode 只能是 headless 或 session")
    return Card(name=meta["name"], title=meta.get("title") or meta["name"], level=level,
                actions=acts if isinstance(acts, list) else [acts], body=m.group(2), path=path,
                tools=tools, hints=as_list("hints"), prepare=prepare, mode=mode)
```

- [ ] **Step 4: 跑全部测试**

Run: `.venv/bin/python -m pytest -q`
Expected: 全部 PASS（原有 459 个测试不受影响）

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: 做法卡头加 tools/hints/prepare/mode" -- core/cards.py tests/test_cards.py
```

---

### Task 3: 闸门 gate_hook

**Files:**
- Create: `core/gate_hook.py`
- Test: `tests/test_gate_hook.py`

- [ ] **Step 1: 写失败的测试**

```python
import io
import json

from core import gate_hook, toolspec

TOOLS = toolspec.parse_tools(["Bash(ickey-ops-cli ones message *)=read",
                              "Bash(ickey-ops-cli ones message * *)=internal",
                              "mcp__digital-buyer__db_answer_ask=external"])
W7 = "ickey-ops-cli ones message 7 '已处理'"    # 标准写法：shlex.join 给中文加单引号
STEP = {"tool": "Bash", "input": {"command": W7}}


def spec(tmp_path, mode="execute", steps=(STEP,)):
    p = tmp_path / "spec.json"
    p.write_text(json.dumps({"mode": mode, "tools": [list(t) for t in TOOLS], "steps": list(steps),
                             "log": str(tmp_path / "gate.log")}, ensure_ascii=False), encoding="utf-8")
    return p


def ask(p, tool, inp):
    out = io.StringIO()
    gate_hook.main([str(p)], io.StringIO(json.dumps({"tool_name": tool, "tool_input": inp})), out)
    d = json.loads(out.getvalue())["hookSpecificOutput"]
    assert d["hookEventName"] == "PreToolUse"
    return d["permissionDecision"], d["permissionDecisionReason"]


def log(tmp_path):
    return [json.loads(x) for x in (tmp_path / "gate.log").read_text(encoding="utf-8").splitlines()]


def test_read_allowed_in_both_modes(tmp_path):
    for mode in ("prepare", "execute"):
        assert ask(spec(tmp_path, mode), "Bash", {"command": "ickey-ops-cli ones message 7"})[0] == "allow"


def test_prepare_denies_writes_without_locking(tmp_path):
    p = spec(tmp_path, "prepare")
    d, why = ask(p, "Bash", {"command": W7})
    assert d == "deny" and "写进计划" in why
    assert ask(p, "Bash", {"command": "ickey-ops-cli ones message 7"})[0] == "allow"


def test_execute_allows_planned_write_once(tmp_path):
    p = spec(tmp_path)
    assert ask(p, "Bash", {"command": W7, "description": "发评论"})[0] == "allow"
    d, why = ask(p, "Bash", {"command": W7})
    assert d == "deny"   # 同一步不能做两遍
    assert ask(p, "Bash", {"command": "ickey-ops-cli ones message 7"})[0] == "deny"   # 停下之后连只读也拒绝
    assert [x["allow"] for x in log(tmp_path)] == [True, False, False]
    assert log(tmp_path)[0]["write"] and log(tmp_path)[1]["locked"]


def test_execute_unplanned_write_locks(tmp_path):
    p = spec(tmp_path)
    assert ask(p, "Bash", {"command": "ickey-ops-cli ones message 8 '已处理'"})[0] == "deny"
    assert ask(p, "Bash", {"command": W7})[0] == "deny"


def test_unknown_tool_denied_not_locked(tmp_path):
    p = spec(tmp_path)
    assert ask(p, "Read", {"file_path": "/etc/passwd"})[0] == "deny"
    assert ask(p, "Bash", {"command": W7})[0] == "allow"


def test_mcp_step_matches_regardless_of_key_order(tmp_path):
    step = {"tool": "mcp__digital-buyer__db_answer_ask", "input": {"ticket_id": 1, "ask_id": 2, "answer": "按 A 报"}}
    p = spec(tmp_path, steps=[step])
    assert ask(p, step["tool"], {"answer": "按 A 报", "ask_id": 2, "ticket_id": 1})[0] == "allow"


def test_any_error_denies(tmp_path):
    out = io.StringIO()
    gate_hook.main([str(tmp_path / "nope.json")], io.StringIO("{}"), out)
    assert json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"
    out = io.StringIO()
    gate_hook.main([str(spec(tmp_path))], io.StringIO("不是 JSON"), out)
    assert json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `.venv/bin/python -m pytest tests/test_gate_hook.py -q`
Expected: FAIL（`ModuleNotFoundError: core.gate_hook`）

- [ ] **Step 3: 写实现**

```python
"""PreToolUse 钩子（DESIGN Q39）：执行器每调一次工具，claude 先跑一次这个脚本，问能不能调。

    python -m core.gate_hook <规格文件>

规格文件（JSON）：mode（prepare / execute）、tools（[[模板, 风险]]）、steps（批准的写操作 [{tool, input}]）、
log（判断记录，一行一条）。
- prepare：只读的放行；写的一律拒绝——要做的写操作写进计划，等本人批准。
- execute：只读的放行；写的必须对上计划里还没做过的一步，对不上就拒绝，
  并且之后所有调用都拒绝（办到一半，停下）。
任何异常都按拒绝处理。模块顶层只 import 标准库，别的放进 main 的 try 里，出错也能回"拒绝"。"""
import json
import sys


def _out(allow, reason):
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                              "permissionDecision": "allow" if allow else "deny",
                                              "permissionDecisionReason": reason}}, ensure_ascii=False)


def decide(spec, history, tool, inp):
    """history：这次办理之前的判断记录。返回 (放行?, 原因, 要额外记下的字段)。"""
    from . import toolspec
    tools = [(p, r) for p, r in spec["tools"]]
    if any(h.get("locked") for h in history):
        return False, "前面有一步被拦下了，这次办理已经停下", {"locked": True}
    risk, key, why = toolspec.classify(tools, tool, inp)
    if risk is None:
        return False, why, {}
    if risk == toolspec.RISKS["read"]:
        return True, "只读", {}
    if spec["mode"] != "execute":
        return False, "准备阶段不能改东西：把这一步写进计划里的 steps，等本人批准", {"write": True}
    wanted = [toolspec.classify(tools, s["tool"], s["input"])[1] for s in spec["steps"]]
    for h in history:
        if h.get("allow") and h.get("write") and tuple(h["key"]) in wanted:
            wanted.remove(tuple(h["key"]))
    if key in wanted:
        return True, "计划里的一步", {"write": True, "key": list(key)}
    return False, "计划里没有这一步（或者已经做过了），停下", {"write": True, "locked": True}


def main(argv=None, stdin=None, stdout=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    try:
        import fcntl
        import time
        path = (sys.argv[1:] if argv is None else argv)[0]
        with open(path, encoding="utf-8") as f:
            spec = json.load(f)
        ev = json.loads(stdin.read())
        tool, inp = ev.get("tool_name"), ev.get("tool_input")
        with open(spec["log"], "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            history = [json.loads(x) for x in f.read().splitlines() if x.strip()]
            allow, reason, extra = decide(spec, history, tool, inp)
            f.write(json.dumps({"t": int(time.time()), "tool": tool, "input": inp, "allow": allow,
                                "reason": reason, **extra}, ensure_ascii=False) + "\n")
        stdout.write(_out(allow, reason))
    except BaseException:  # noqa: BLE001  闸门自己出错：宁可什么都不做
        stdout.write(_out(False, "闸门出错，按拒绝处理"))


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: 跑测试，确认通过**

Run: `.venv/bin/python -m pytest tests/test_gate_hook.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add core/gate_hook.py tests/test_gate_hook.py
git commit -m "feat: 办事闸门（PreToolUse 钩子），只放行计划里的写操作" -- core/gate_hook.py tests/test_gate_hook.py
```

---

### Task 4: runs 表，以及 failed / bypassed 的口径

**Files:**
- Modify: `core/store.py`（SCHEMA、get_run）
- Modify: `core/distill.py:44-63`（`_cases`、`_pending`、`_case_text`）
- Modify: `core/actions.py`（finish）
- Test: `tests/test_store.py`、`tests/test_distill.py`、`tests/test_actions.py`（追加）

- [ ] **Step 1: 写失败的测试**

tests/test_store.py 追加：

```python
def test_runs_table(con):
    rid = con.execute("insert into runs(item_id,card,status,created_at,updated_at) values('t1','c','want',1,1)").lastrowid
    r = store.get_run(con, rid)
    assert r["status"] == "want" and r["plan"] == "" and r["calls"] == "[]" and r["auto"] == 0
    assert store.get_run(con, 999) is None
```

tests/test_distill.py 追加（这个文件已经有 `rules` 的测试和 `fake_llm`，照它们的写法造一张卡、一条 failed 反馈）：

```python
def test_failed_runs_feed_rules(cfg, con):
    add_card(cfg, "a")
    con.execute("insert into items(id,kind,card,title,status) values('t1','todo','a','发评论','open')")
    for i in range(3):
        con.execute("insert into feedback(item_id,card,kind,outcome,reason,before,after,at) "
                    "values('t1','a','todo','failed','流转名不对','1. 改状态：Bash ...','',?)", (i,))
    con.commit()
    assert distill._pending(con, "a") == 3
    texts = [distill._case_text(r, []) for r in distill._cases(con, "a")]
    assert all("执行到一半失败" in t and "流转名不对" in t for t in texts)
```

（如果 test_distill.py 里还没有 import `add_card`，从 tests.helpers 补上。）

tests/test_actions.py 追加：

```python
def test_done_after_unfinished_plan_is_bypassed(cfg, con):
    put_todo(con)   # 文件里已有的 put_todo：t1、card=a、open 的待办
    con.execute("insert into runs(item_id,card,status,plan,created_at,updated_at) "
                "values('t1','a','half','[{\"tool\":\"Bash\",\"input\":{}}]',1,1)")
    con.commit()
    assert actions.finish(con, {}, "t1", "done")["ok"]
    assert outcomes(con) == ["bypassed"]


def test_done_after_query_only_run_is_adopted(cfg, con):
    put_todo(con)
    con.execute("insert into runs(item_id,card,status,plan,created_at,updated_at) values('t1','a','ready','[]',1,1)")
    con.commit()
    actions.finish(con, {}, "t1", "done")
    assert outcomes(con) == ["adopted"]
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `.venv/bin/python -m pytest tests/test_store.py tests/test_distill.py tests/test_actions.py -q`
Expected: FAIL（`no such table: runs`、`_pending` 是 0、outcome 是 adopted）

- [ ] **Step 3: 写实现**

core/store.py 的 SCHEMA 里，在 `create table if not exists meta` 那一行前面加：

```sql
create table if not exists runs(
  id integer primary key autoincrement, item_id text, card text, status text,
  plan text default '', approved text default '', auto int default 0,
  summary text default '', findings text default '', undo text default '', ask text default '',
  error text default '', calls text default '[]', created_at int, updated_at int, ended_at int);
create index if not exists runs_item on runs(item_id, id);
create index if not exists runs_status on runs(status, id);
```

在 `get_item` 后面加：

```python
def get_run(con, run_id):
    return con.execute("select * from runs where id=?", (run_id,)).fetchone()
```

core/distill.py：`_cases` 和 `_pending` 里的 `outcome in ('edited','rejected','corrected')` 都改成 `outcome in ('edited','rejected','corrected','failed')`。`_case_text` 在 `if r["outcome"] == "rejected":` 那一段后面加：

```python
    if r["outcome"] == "failed":
        return f"照计划执行到一半失败了（{mask(r['reason'] or '没说', extra)}）：{mask(r['before'], extra)}"
```

core/actions.py 在 `finish` 前面加：

```python
def _plan_not_done(con, item_id):
    """这件活最近一次"让它去办"有写操作、但没办成（不管是没批、被拦、还是失败）。"""
    r = con.execute("select status, plan from runs where item_id=? order by id desc limit 1", (item_id,)).fetchone()
    return bool(r) and r["status"] != "done" and (r["plan"] or "[]") != "[]"
```

在 finish 里 `new, outcome = (...)` 那一行后面紧接着加：

```python
    if outcome == "adopted" and _plan_not_done(con, item_id):   # 它没办成、本人自己办的：不算它的功劳
        outcome = "bypassed"
```

- [ ] **Step 4: 跑全部测试**

Run: `.venv/bin/python -m pytest -q`
Expected: 全部 PASS

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: runs 表；执行失败作为沉淀原料，没办成的计划不算采纳" -- core/store.py core/distill.py core/actions.py tests/test_store.py tests/test_distill.py tests/test_actions.py
```

---

### Task 5: 执行器 executor

**Files:**
- Create: `core/executor.py`
- Test: `tests/test_executor.py`

- [ ] **Step 1: 写失败的测试**

```python
import json
import subprocess

import pytest

from core import cards, executor


def card(tools):
    return cards.parse("---\nname: x\ntools: [" + ", ".join(tools) + "]\n---\n")


@pytest.fixture
def claude_json(tmp_path, cfg):
    p = tmp_path / "claude.json"
    p.write_text(json.dumps({"mcpServers": {"digital-buyer": {"type": "stdio", "command": "node", "args": ["mcp.ts"]},
                                            "other": {"command": "x"}}}), encoding="utf-8")
    cfg.extra["work"] = {"claude_json": str(p), "extra_path": ["~/bin-x"], "model": "opus"}
    return p


def runner_ok(result, calls=()):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        with open(kw["cwd"] + "/gate.log", "a", encoding="utf-8") as f:
            for c in calls:
                f.write(json.dumps(c, ensure_ascii=False) + "\n")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"type": "result", "is_error": False,
                                                                "structured_output": result}), "")
    run.seen = seen
    return run


def test_isolation_flags(cfg, claude_json, tmp_path):
    c = card(["mcp__digital-buyer__db_get_ticket=read"])
    run = runner_ok({"ok": True, "summary": "s", "error": ""})
    out, calls = executor.run(cfg, c, tmp_path / "r1", "prepare", [], executor.DONE_SCHEMA, "sys", "prompt", runner=run)
    cmd = run.seen["cmd"]
    val = lambda flag: cmd[cmd.index(flag) + 1]   # noqa: E731
    assert val("--tools") == "" and val("--setting-sources") == "" and val("--permission-prompts") == "none"
    assert "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd and val("--model") == "opus"
    assert list(json.loads(val("--mcp-config"))["mcpServers"]) == ["digital-buyer"]
    hook = json.loads(val("--settings"))["hooks"]["PreToolUse"][0]
    assert hook["matcher"] == "*" and "core.gate_hook" in hook["hooks"][0]["command"]
    spec = json.loads((tmp_path / "r1" / "spec.json").read_text(encoding="utf-8"))
    assert spec["mode"] == "prepare" and spec["tools"] == [["mcp__digital-buyer__db_get_ticket", 0]]
    env = run.seen["kw"]["env"]
    assert env["PATH"].split(":")[0].endswith("/bin-x") and "PYTHONPATH" in env
    assert out == {"ok": True, "summary": "s", "error": ""} and calls == []


def test_bash_card_gets_bash_only(cfg, claude_json, tmp_path):
    run = runner_ok({"ok": True, "summary": "", "error": ""})
    executor.run(cfg, card(["Bash(ickey-ops-cli ones list **)=read"]), tmp_path / "r", "prepare", [], {}, "s", "p",
                 runner=run)
    cmd = run.seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == "Bash"
    assert json.loads(cmd[cmd.index("--mcp-config") + 1]) == {"mcpServers": {}}


def test_calls_read_back_and_old_log_cleared(cfg, claude_json, tmp_path):
    d = tmp_path / "r"
    d.mkdir()
    (d / "gate.log").write_text('{"tool":"旧的"}\n', encoding="utf-8")
    run = runner_ok({"ok": True, "summary": "", "error": ""}, calls=[{"tool": "Bash", "allow": True}])
    _, calls = executor.run(cfg, card(["Bash(ls *)=read"]), d, "execute",
                            [{"tool": "Bash", "input": {"command": "ls a"}, "desc": "看"}], {}, "s", "p", runner=run)
    assert calls == [{"tool": "Bash", "allow": True}]
    assert json.loads((d / "spec.json").read_text())["steps"] == [{"tool": "Bash", "input": {"command": "ls a"}}]


def test_missing_mcp_server(cfg, claude_json, tmp_path):
    with pytest.raises(executor.ExecError, match="没配 MCP 服务"):
        executor.run(cfg, card(["mcp__nope__x=read"]), tmp_path / "r", "prepare", [], {}, "s", "p",
                     runner=runner_ok({}))


def test_timeout_and_errors(cfg, claude_json, tmp_path):
    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)
    with pytest.raises(executor.ExecTimeout):
        executor.run(cfg, card(["Bash(ls *)=read"]), tmp_path / "r", "prepare", [], {}, "s", "p", runner=slow)

    def bad(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, json.dumps({"type": "result", "is_error": True,
                                                               "result": "预算用完"}), "")
    with pytest.raises(executor.ExecError, match="预算用完"):
        executor.run(cfg, card(["Bash(ls *)=read"]), tmp_path / "r", "prepare", [], {}, "s", "p", runner=bad)

    def no_struct(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"type": "result", "result": "随便说说"}), "")
    with pytest.raises(executor.ExecError, match="没按格式"):
        executor.run(cfg, card(["Bash(ls *)=read"]), tmp_path / "r", "prepare", [], {}, "s", "p", runner=no_struct)
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `.venv/bin/python -m pytest tests/test_executor.py -q`
Expected: FAIL（`ModuleNotFoundError: core.executor`）

- [ ] **Step 3: 写实现**

```python
"""无头 claude 带工具办事（DESIGN Q27、Q39）。边界靠 PreToolUse 钩子（core/gate_hook.py），不靠提示词：
- 不读任何 settings 文件（--setting-sources ""），钩子单独由 --settings 给；
- 只加载这张卡用得到的 MCP 服务（--strict-mcp-config），服务配置从本机 ~/.claude.json 里取（Q31：只用本机已有的）；
- 内置工具只在卡里写了 Bash(...) 时给 Bash，其余一概不给；
- 其余会弹权限确认的调用一律拒绝（--permission-prompts none）。"""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from . import config as config_mod
from . import toolspec
from .llm import _parse_output

TIMEOUT = 600
PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "findings": {"type": "string"},
        "steps": {"type": "array", "items": {"type": "object", "properties": {
            "tool": {"type": "string"}, "input": {"type": "object"}, "desc": {"type": "string"}},
            "required": ["tool", "input", "desc"]}},
        "undo": {"type": "string"},
        "ask": {"type": "string"}},
    "required": ["summary", "findings", "steps", "undo", "ask"]}
DONE_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "summary": {"type": "string"}, "error": {"type": "string"}},
    "required": ["ok", "summary", "error"]}


class ExecError(RuntimeError):
    pass


class ExecTimeout(ExecError):
    pass


def work_cfg(cfg):
    return cfg.extra.get("work", {})


def mcp_servers(cfg, names):
    if not names:
        return {}
    p = Path(work_cfg(cfg).get("claude_json") or "~/.claude.json").expanduser()
    try:
        have = json.loads(p.read_text(encoding="utf-8")).get("mcpServers") or {}
    except (OSError, ValueError):
        have = {}
    missing = [n for n in names if n not in have]
    if missing:
        raise ExecError(f"本机没配 MCP 服务：{'、'.join(missing)}")
    return {n: have[n] for n in names}


def child_env(cfg):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(config_mod.ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    extra = [str(Path(p).expanduser()) for p in work_cfg(cfg).get("extra_path", [])]
    env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env


def build_cmd(cfg, card, spec_path, schema, system, prompt):
    hook = f"{shlex.quote(sys.executable)} -m core.gate_hook {shlex.quote(str(spec_path))}"
    settings = {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": hook,
                                                                      "timeout": 30}]}]}}
    w = work_cfg(cfg)
    return ["claude", "-p", prompt, "--model", w.get("model", "sonnet"),
            "--tools", "Bash" if toolspec.has_bash(card.tools) else "",
            "--strict-mcp-config", "--mcp-config",
            json.dumps({"mcpServers": mcp_servers(cfg, toolspec.servers(card.tools))}, ensure_ascii=False),
            "--setting-sources", "", "--settings", json.dumps(settings, ensure_ascii=False),
            "--permission-mode", "default", "--permission-prompts", "none",
            "--no-session-persistence", "--max-budget-usd", str(w.get("max_budget_usd", 2)),
            "--output-format", "json", "--json-schema", json.dumps(schema, ensure_ascii=False),
            "--system-prompt", system]


def read_calls(run_dir):
    p = Path(run_dir) / "gate.log"
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def run(cfg, card, run_dir, mode, steps, schema, system, prompt, runner=subprocess.run, timeout=TIMEOUT):
    """跑一次。返回 (结构化结果, 闸门记录)。出错抛 ExecError，超时抛 ExecTimeout（闸门记录用 read_calls 取）。"""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "gate.log").unlink(missing_ok=True)
    spec = {"mode": mode, "tools": [list(t) for t in card.tools],
            "steps": [{"tool": s["tool"], "input": s["input"]} for s in steps], "log": str(run_dir / "gate.log")}
    spec_path = run_dir / "spec.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    cmd = build_cmd(cfg, card, spec_path, schema, system, prompt)
    try:
        r = runner(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout, cwd=str(run_dir),
                   env=child_env(cfg))
    except subprocess.TimeoutExpired:
        raise ExecTimeout("超时")
    except OSError:
        raise ExecError("找不到 claude 命令")
    calls = read_calls(run_dir)
    try:
        out = _parse_output(r.stdout)
    except ValueError:
        raise ExecError(f"claude 退出码 {r.returncode}")
    if not isinstance(out, dict):
        raise ExecError("claude 没按格式交结果")
    if r.returncode != 0 or out.get("is_error"):
        raise ExecError("claude 出错：" + str(out.get("result") or out.get("subtype") or "")[:200])
    so = out.get("structured_output")
    if not isinstance(so, dict):
        raise ExecError("claude 没按格式交结果")
    return so, calls
```

- [ ] **Step 4: 跑测试，确认通过**

Run: `.venv/bin/python -m pytest tests/test_executor.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add core/executor.py tests/test_executor.py
git commit -m "feat: 执行器：隔离的无头 claude，钩子当边界" -- core/executor.py tests/test_executor.py
```

---

### Task 6: 办事流程（上）——挂卡、准备、批准、驳回

**Files:**
- Create: `core/work.py`
- Test: `tests/test_work.py`

- [ ] **Step 1: 写失败的测试**

```python
import json

import pytest

from core import cards, executor, store, work

BUYER = ("---\nname: buyer-answer\ntitle: 回答采购数字人\nlevel: 0\nhints: [回答采购数字人]\n"
         "tools: [mcp__digital-buyer__db_get_ticket=read, mcp__digital-buyer__db_answer_ask=external]\n---\n## 怎么做\n查单子再答\n")
ONES = ("---\nname: ones\ntitle: ONES\nlevel: {level}\n"
        "tools: [Bash(ickey-ops-cli ones message *)=read, Bash(ickey-ops-cli ones message * *)=internal]\n---\n")
ANSWER = {"tool": "mcp__digital-buyer__db_answer_ask", "input": {"ticket_id": 3, "ask_id": 9, "answer": "按 A 家报"},
          "desc": "回答数字人"}


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """办到一半会调 notify.send：测试里一律不弹真的系统通知。要看提醒的用例自己再换。"""
    monkeypatch.setattr(work.notify, "send", lambda *a, **k: False)


def load(cfg, *texts):
    for i, t in enumerate(texts):
        (cfg.cards_dir / f"c{i}.md").write_text(t, encoding="utf-8")
    return cards.load_all(cfg.cards_dir)


def put_todo(con, id_="b-ask-9", card="", hint="回答采购数字人", kind="todo", status="open"):
    con.execute("insert into items(id,kind,source,conv,card,hint,title,action,place,status,created_at) "
                "values(?,?,?,?,?,?,?,?,?,?,1)", (id_, kind, "buyer", "b:3", card, hint, "采购数字人在问：选哪家",
                                                  "A 和 B 选哪家", "来自 采购数字人", status))
    con.commit()


def fake_exec(*results):
    """按顺序返回结果；元素是异常就抛出。记下每次的 mode 和 steps。"""
    seq = list(results)
    calls = []

    def f(cfg, card, run_dir, mode, steps, schema, system, prompt):
        calls.append({"mode": mode, "steps": steps, "prompt": prompt, "system": system})
        r = seq.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r
    f.calls = calls
    return f


def plan(steps=(ANSWER,), ask=""):
    return {"summary": "建议按 A 家报", "findings": "A 便宜 5%", "steps": list(steps), "undo": "再答一次纠正",
            "ask": ask}, [{"tool": "mcp__digital-buyer__db_get_ticket", "input": {"id": 3}, "allow": True}]


def test_bind_by_hint(cfg, con):
    all_cards = load(cfg, BUYER)
    put_todo(con)
    put_todo(con, "x", hint="别的")
    assert work.bind_cards(con, all_cards) == 1
    assert store.get_item(con, "b-ask-9")["card"] == "buyer-answer"


def test_prepare_auto_makes_ready_plan(cfg, con):
    all_cards = load(cfg, BUYER)
    put_todo(con)
    ex = fake_exec(plan())
    assert work.run_once(cfg, {}, all_cards, execute=ex, log=lambda *_: None) == "prepare"
    r = work.latest(con, "b-ask-9")
    assert r["status"] == "ready" and json.loads(r["plan"]) == [ANSWER] and r["summary"] == "建议按 A 家报"
    assert ex.calls[0]["mode"] == "prepare" and "A 和 B 选哪家" in ex.calls[0]["prompt"]
    assert json.loads(r["calls"])[0]["tool"] == "mcp__digital-buyer__db_get_ticket"
    assert work.run_once(cfg, {}, all_cards, execute=ex, log=lambda *_: None) is None   # 没有下一件


def test_manual_card_and_reply_items_not_auto_prepared(cfg, con):
    all_cards = load(cfg, BUYER.replace("level: 0\n", "level: 0\nprepare: manual\n"))
    put_todo(con, card="buyer-answer")
    put_todo(con, "r1", card="buyer-answer", kind="reply")
    assert work.run_once(cfg, {}, all_cards, execute=fake_exec(), log=lambda *_: None) is None
    assert work.request_prepare(con, all_cards, "r1")["ok"] is False
    assert work.request_prepare(con, all_cards, "b-ask-9")["ok"]
    assert work.request_prepare(con, all_cards, "b-ask-9")["error"] == "已经在办了"
    assert work.run_once(cfg, {}, all_cards, execute=fake_exec(plan()), log=lambda *_: None) == "prepare"


def test_prepare_rejects_plan_with_unlisted_tool(cfg, con):
    all_cards = load(cfg, BUYER)
    put_todo(con)
    bad = dict(ANSWER, tool="mcp__digital-buyer__db_wake_ticket")
    work.run_once(cfg, {}, all_cards, execute=fake_exec(plan([bad])), log=lambda *_: None)
    r = work.latest(con, "b-ask-9")
    assert r["status"] == "failed" and "卡上没写" in r["error"]


def test_prepare_failure_and_timeout(cfg, con):
    all_cards = load(cfg, BUYER)
    put_todo(con)
    put_todo(con, "b-ask-10")
    ex = fake_exec(executor.ExecError("claude 出错：x"), executor.ExecTimeout("超时"))
    work.run_once(cfg, {}, all_cards, execute=ex, log=lambda *_: None)
    work.run_once(cfg, {}, all_cards, execute=ex, log=lambda *_: None)
    errs = sorted(work.latest(con, i)["error"] for i in ("b-ask-9", "b-ask-10"))
    assert [work.latest(con, i)["status"] for i in ("b-ask-9", "b-ask-10")] == ["failed", "failed"]
    assert "超时" in "".join(errs) and "没拟出来" in "".join(errs)


def test_plan_steps_normalized_and_reads_dropped(cfg, con):
    c = load(cfg, ONES.format(level=0))["ones"]
    steps = work.check_steps(c, [{"tool": "Bash", "input": {"command": "ickey-ops-cli ones message 7"}, "desc": "看"},
                                 {"tool": "Bash", "input": {"command": 'ickey-ops-cli ones message 7 "好的"'},
                                  "desc": "评论"}])
    assert steps == [{"tool": "Bash", "input": {"command": "ickey-ops-cli ones message 7 '好的'"}, "desc": "评论"}]
    with pytest.raises(ValueError):
        work.check_steps(c, [{"tool": "Bash", "input": {"command": "rm -rf /"}, "desc": ""}])


def ready_run(cfg, con, all_cards, steps=(ANSWER,)):
    put_todo(con)
    work.run_once(cfg, {}, all_cards, execute=fake_exec(plan(steps)), log=lambda *_: None)
    return work.latest(con, "b-ask-9")["id"]


def test_approve_as_is_and_edited(cfg, con):
    all_cards = load(cfg, BUYER)
    rid = ready_run(cfg, con, all_cards)
    edited = [dict(ANSWER, input=dict(ANSWER["input"], answer="按 B 家报"))]
    assert work.approve(con, all_cards, rid, edited)["ok"]
    r = store.get_run(con, rid)
    assert r["status"] == "queued" and json.loads(r["approved"])[0]["input"]["answer"] == "按 B 家报"
    assert work.approve(con, all_cards, rid)["error"] == "这份计划已经处理过了"


def test_approve_cannot_add_new_tool_or_empty(cfg, con):
    all_cards = load(cfg, BUYER.replace("db_answer_ask=external]", "db_answer_ask=external, mcp__digital-buyer__db_wake_ticket=internal]"))
    rid = ready_run(cfg, con, all_cards)
    wake = {"tool": "mcp__digital-buyer__db_wake_ticket", "input": {"id": 3}, "desc": "叫醒"}
    assert "已有的步骤" in work.approve(con, all_cards, rid, [ANSWER, wake])["error"]
    assert "一步都没留" in work.approve(con, all_cards, rid, [])["error"]


def test_reject_records_feedback(cfg, con):
    all_cards = load(cfg, BUYER)
    rid = ready_run(cfg, con, all_cards)
    assert work.reject(con, all_cards, rid, "理解错了")["ok"]
    assert store.get_run(con, rid)["status"] == "rejected"
    f = con.execute("select * from feedback").fetchone()
    assert (f["outcome"], f["card"], f["reason"]) == ("rejected", "buyer-answer", "理解错了")
    assert store.get_item(con, "b-ask-9")["status"] == "open"    # 事项还在，本人自己办
    assert work.run_once(cfg, {}, all_cards, execute=fake_exec(), log=lambda *_: None) is None   # 不再自动拟


def test_query_only_plan_cannot_be_approved(cfg, con):
    all_cards = load(cfg, BUYER)
    rid = ready_run(cfg, con, all_cards, steps=())
    assert store.get_run(con, rid)["status"] == "ready"
    assert work.approve(con, all_cards, rid)["error"] == "这件只是查询，不用执行"


def test_auto_queue_when_level_allows(cfg, con):
    cfg.allow_auto = True
    all_cards = load(cfg, ONES.format(level=1))
    put_todo(con, "t1", card="ones", hint="")
    step = {"tool": "Bash", "input": {"command": "ickey-ops-cli ones message 7 好的"}, "desc": "评论"}
    work.run_once(cfg, {}, all_cards, execute=fake_exec(plan([step])), log=lambda *_: None)
    r = work.latest(con, "t1")
    assert r["status"] == "queued" and r["auto"] == 1


def test_external_never_auto(cfg, con):
    cfg.allow_auto = True
    all_cards = load(cfg, BUYER.replace("level: 0", "level: 1"))
    ready_run(cfg, con, all_cards)
    assert work.latest(con, "b-ask-9")["status"] == "ready"
```

- [ ] **Step 2: 跑测试，确认失败**

Run: `.venv/bin/python -m pytest tests/test_work.py -q`
Expected: FAIL（`ModuleNotFoundError: core.work`）

- [ ] **Step 3: 写实现**（core/work.py 的上半部分。Task 7 接着往这个文件里加执行和清理，`run_once` 先写完整，`_execute` 和 `cleanup` 先留最小实现，下一个任务补全）

```python
"""让它去办（DESIGN Q27–Q43）。一件活的一次办理是 runs 表里的一行：

want（等准备）→ preparing → ready（拟好了，等本人）→ queued（批准了，等执行）→ running → done / half（办到一半）
旁支：failed（没拟出来）、rejected（本人不让办）、stale（事项先关掉了）。

一次只办一件：准备和执行都在 run_once 里做，拿 data/work.lock；网页进程里一个后台线程循环调它（Worker）。"""
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import traceback

from . import executor, feedback, gate, notify, pipeline, store, toolspec
from .actions import _card_level_now
from .mask import mask

KEEP = 90 * 86400
STUCK = 15 * 60
MAX_STEPS = 20
ACTIVE = ("want", "preparing", "ready", "queued", "running")

SYSTEM_PREPARE = """你在替{me}办一件活。现在是准备阶段：只许用只读工具查资料，不许做任何改动——写操作会被拒绝。
查清楚后交计划：
- summary：一句话说打算怎么办；只读的活就写查到的结论；
- findings：查到的要点，给{me}核对用；
- steps：要做的每一步写操作，tool 写工具全名，input 写完整参数，desc 用一句中文说这一步做什么；只读的活 steps 为空；
- undo：万一做错了怎么撤回；
- ask：拿不准、需要{me}拍板的地方，没有就留空。不要编。
Bash 命令要写成标准引号形式；被拒绝时按提示的写法改。"""
SYSTEM_EXECUTE = """你在替{me}执行一份已经批准的计划。按顺序执行"已批准的计划"里的每一步，tool 和 input 原样照抄，一个字都不要改；
需要时可以再用只读工具核对。任何一步被拒绝或出错，立刻停下，不要重试，也不要换别的办法。
ok 为 true 表示每一步都成功了；summary 一句话说办成了什么；出错时 error 写清楚停在哪一步、为什么。"""


def card_for(all_cards, item):
    """这件事项能不能让它后台去办：待办、卡上有工具白名单、不是开会话办的卡。"""
    if not item or item["kind"] != "todo":
        return None
    c = all_cards.get(item["card"] or "")
    return c if c and c.tools and c.mode == "headless" else None


def bind_cards(con, all_cards):
    """卡头 hints 写了的：同样提示的未分类事项直接挂到这张卡上（比如采购数字人的问题）。"""
    n = 0
    for c in all_cards.values():
        for h in c.hints:
            n += con.execute("update items set card=? where card='' and hint=? and status='open' and card_by_me=0",
                             (c.name, h)).rowcount
    con.commit()
    return n


def latest(con, item_id):
    return con.execute("select * from runs where item_id=? order by id desc limit 1", (item_id,)).fetchone()


def run_dir(cfg, run_id):
    return cfg.data_dir / "runs" / str(int(run_id))


def _steps(raw):
    try:
        v = json.loads(raw or "[]")
    except ValueError:
        return []
    return v if isinstance(v, list) else []


def steps_text(steps):
    return "\n".join(f"{i}. {s.get('desc', '')}：{s['tool']} {json.dumps(s['input'], ensure_ascii=False)}"
                     for i, s in enumerate(steps, 1))


def check_steps(card, steps):
    """模型或本人给的计划 → 规整后的写操作列表。只读的步骤丢掉；卡上没写的操作直接判错。"""
    if not isinstance(steps, list):
        raise ValueError("计划格式不对")
    out = []
    for s in steps:
        if not isinstance(s, dict) or not isinstance(s.get("tool"), str) or not isinstance(s.get("input"), dict):
            raise ValueError("计划格式不对")
        inp = dict(s["input"])
        if s["tool"] == "Bash":
            canon = toolspec.canonical(str(inp.get("command") or ""))
            if canon is None:
                raise ValueError("计划里有一条命令的引号没配对")
            inp = {"command": canon}
        risk, _, why = toolspec.classify(card.tools, s["tool"], inp)
        if risk is None:
            raise ValueError(f"计划里有卡上没写的操作：{why}")
        if risk == toolspec.RISKS["read"]:
            continue
        out.append({"tool": s["tool"], "input": inp, "desc": " ".join(str(s.get("desc") or "").split())[:200]})
    if len(out) > MAX_STEPS:
        raise ValueError(f"计划超过 {MAX_STEPS} 步，拆小一点")
    return out


def _risk(card, steps):
    return max(toolspec.classify(card.tools, s["tool"], s["input"])[0] for s in steps)


def _same(a, b):
    return [(s["tool"], s["input"]) for s in a] == [(s["tool"], s["input"]) for s in b]


def _set(con, run_id, frm, **fields):
    """按状态条件更新一次办理；返回是否更新到了。"""
    frm = (frm,) if isinstance(frm, str) else tuple(frm)
    sets = ", ".join(f"{k}=?" for k in fields)
    return con.execute(f"update runs set {sets} where id=? and status in ({','.join('?' * len(frm))})",
                       (*fields.values(), run_id, *frm)).rowcount


def _calls_json(cfg, calls):
    return json.dumps([{"t": c.get("t"), "tool": c.get("tool"), "allow": bool(c.get("allow")),
                        "write": bool(c.get("write")), "reason": c.get("reason", ""),
                        "input": mask(json.dumps(c.get("input"), ensure_ascii=False), cfg.mask_extra)[:500]}
                       for c in calls], ensure_ascii=False)


def _prompt(con, cfg, card, item, plan=None):
    mx = cfg.mask_extra
    msgs = con.execute("select * from messages where conv=? order by msg_time desc limit 8",
                       (item["conv"],)).fetchall()[::-1]
    lines = [f"{'我' if not m['inbound'] else m['sender']}：{mask(m['content'] or '', mx)}"
             for m in msgs if m["msg_type"] == "text"]
    parts = [f"## 本人\n{cfg.profile()}",
             f"## 做法卡：{card.title}\n{card.body.strip()}",
             "## 这件活\n" + json.dumps({"事项编号": item["id"], "所在": item["conv"] or "",
                                       "标题": mask(item["title"] or "", mx),
                                       "要做的事": mask(item["action"] or item["draft"] or "", mx),
                                       "来自": item["place"] or ""}, ensure_ascii=False, indent=1)]
    if lines:
        parts.append("## 最近的消息\n" + "\n".join(lines))
    if plan is not None:
        parts.append("## 已批准的计划\n" + json.dumps([{"tool": s["tool"], "input": s["input"]} for s in plan],
                                                    ensure_ascii=False, indent=1))
    return "\n\n".join(parts)


def request_prepare(con, all_cards, item_id, now=None):
    """本人点"让它去办"（或"重新拟"）：排队准备。"""
    it = store.get_item(con, item_id)
    if not it:
        return {"ok": False, "error": "找不到这条"}
    if it["status"] != "open":
        return {"ok": False, "error": "这条已经处理过了"}
    c = card_for(all_cards, it)
    if not c:
        return {"ok": False, "error": "这类活还不能让它去办"}
    r = latest(con, item_id)
    if r and r["status"] in ACTIVE:
        return {"ok": False, "error": "已经在办了"}
    now = int(now or time.time())
    rid = con.execute("insert into runs(item_id,card,status,created_at,updated_at) values(?,?,'want',?,?)",
                      (item_id, c.name, now, now)).lastrowid
    con.commit()
    return {"ok": True, "run_id": rid}


def _pick(con, all_cards, now):
    """下一件：先执行已批准的，再准备本人点过的，最后自动准备新进来的。"""
    for status, what in (("queued", "execute"), ("want", "prepare")):
        r = con.execute("select * from runs where status=? order by id limit 1", (status,)).fetchone()
        if r:
            return what, r
    items = con.execute("select * from items where kind='todo' and status='open' and archived=0 and card!='' "
                        "and not exists(select 1 from runs where runs.item_id=items.id) "
                        "order by created_at, id").fetchall()
    for it in items:
        c = card_for(all_cards, it)
        if c and c.prepare == "auto":
            rid = con.execute("insert into runs(item_id,card,status,created_at,updated_at) values(?,?,'want',?,?)",
                              (it["id"], c.name, now, now)).lastrowid
            con.commit()
            return "prepare", store.get_run(con, rid)
    return None, None


def _fail(con, cfg, run, err, now):
    _set(con, run["id"], ("want", "preparing"), status="failed", error=mask(err, cfg.mask_extra)[:300],
         calls=_calls_json(cfg, executor.read_calls(run_dir(cfg, run["id"]))), updated_at=now, ended_at=now)
    con.commit()


def _prepare(con, cfg, all_cards, run, execute, now, log):
    it = store.get_item(con, run["item_id"])
    c = card_for(all_cards, it)
    if not it or it["status"] != "open" or not c or c.name != run["card"]:
        _set(con, run["id"], "want", status="stale", updated_at=now, ended_at=now)
        con.commit()
        return
    if not _set(con, run["id"], "want", status="preparing", updated_at=now):
        return
    con.commit()
    try:
        out, calls = execute(cfg, c, run_dir(cfg, run["id"]), "prepare", [], executor.PLAN_SCHEMA,
                             SYSTEM_PREPARE.format(me=cfg.me), _prompt(con, cfg, c, it))
        steps = check_steps(c, out.get("steps"))
    except executor.ExecTimeout:
        return _fail(con, cfg, run, "准备超时（10 分钟）", int(time.time()))
    except Exception as e:  # noqa: BLE001  模型、网络、格式出错都算没拟出来，不重试（Q29）
        return _fail(con, cfg, run, f"没拟出来：{str(e)[:150]}", int(time.time()))
    mx, now = cfg.mask_extra, int(time.time())
    ask = mask(str(out.get("ask") or ""), mx).strip()[:300]
    _set(con, run["id"], "preparing", status="ready", plan=json.dumps(steps, ensure_ascii=False),
         summary=mask(str(out.get("summary") or ""), mx)[:200], findings=mask(str(out.get("findings") or ""), mx)[:3000],
         undo=mask(str(out.get("undo") or ""), mx)[:500], ask=ask, calls=_calls_json(cfg, calls), updated_at=now)
    if steps and gate.decide(_card_level_now(all_cards, c.name), _risk(c, steps), ask, cfg.allow_auto) == "auto":
        _set(con, run["id"], "ready", status="queued", approved=json.dumps(steps, ensure_ascii=False), auto=1)
    con.commit()
    log(f"拟好了 {it['id']}：{len(steps)} 步")


def approve(con, all_cards, run_id, steps=None, now=None):
    """本人点"照这个办"。steps 不给 = 原样；给了 = 本人改过的（只能改已有步骤的参数、删步骤，不能加新操作）。"""
    r = store.get_run(con, run_id)
    if not r:
        return {"ok": False, "error": "找不到这次办理"}
    if r["status"] != "ready":
        return {"ok": False, "error": "这份计划已经处理过了"}
    plan = _steps(r["plan"])
    if not plan:
        return {"ok": False, "error": "这件只是查询，不用执行"}
    c = all_cards.get(r["card"])
    if not c or not c.tools:
        return {"ok": False, "error": "这类活还不能让它去办"}
    if steps is None:
        steps = plan
    else:
        try:
            steps = check_steps(c, steps)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        if any(s["tool"] not in {p["tool"] for p in plan} for s in steps):
            return {"ok": False, "error": "只能改计划里已有的步骤"}
        if not steps:
            return {"ok": False, "error": "一步都没留：不用办就点\"不让它办\""}
    if not _set(con, run_id, "ready", status="queued", approved=json.dumps(steps, ensure_ascii=False),
                updated_at=int(now or time.time())):
        return {"ok": False, "error": "这份计划已经处理过了"}
    con.commit()
    return {"ok": True}


def reject(con, all_cards, run_id, reason="", now=None):
    """本人不让它办：记驳回，事项留着本人自己办，不再自动拟。"""
    r = store.get_run(con, run_id)
    if not r:
        return {"ok": False, "error": "找不到这次办理"}
    now = int(now or time.time())
    if not _set(con, run_id, "ready", status="rejected", updated_at=now, ended_at=now):
        return {"ok": False, "error": "这份计划已经处理过了"}
    it = store.get_item(con, r["item_id"])
    if it:
        cur = dict(it)
        cur["card"] = r["card"]
        feedback.record(con, cur, "rejected", reason=str(reason or "")[:50], before=steps_text(_steps(r["plan"])),
                        now=now)
        feedback.apply(con, all_cards, cur, "rejected")
    con.commit()
    return {"ok": True}


def _execute(con, cfg, all_cards, conns, run, execute, now, log):
    raise NotImplementedError   # Task 7


def cleanup(con, cfg, conns, now, log=print):
    pass   # Task 7


def run_once(cfg, conns, all_cards, execute=executor.run, log=print, now=None):
    """办一件（准备或执行），返回做了什么（"prepare" / "execute" / None）。"""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    fd = pipeline._lock(cfg.data_dir / "work.lock")
    if fd is None:
        return None
    try:
        con = store.connect(cfg.db_path)
        try:
            now = int(now or time.time())
            cleanup(con, cfg, conns, now, log)
            if store.meta_get(con, "paused") == "1":
                return None
            bind_cards(con, all_cards)
            what, run = _pick(con, all_cards, now)
            if what == "execute":
                _execute(con, cfg, all_cards, conns, run, execute, now, log)
            elif what == "prepare":
                _prepare(con, cfg, all_cards, run, execute, now, log)
            return what
        finally:
            con.close()
    finally:
        os.close(fd)
```

（`re`、`shlex`、`shutil`、`subprocess`、`threading`、`traceback`、`notify` 在 Task 7 才用到，这个任务里先 import 进来也可以。）

- [ ] **Step 4: 跑测试，确认通过**

Run: `.venv/bin/python -m pytest tests/test_work.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add core/work.py tests/test_work.py
git commit -m "feat: 让它去办：挂卡、后台准备、批准、驳回" -- core/work.py tests/test_work.py
```

---

### Task 7: 办事流程（下）——执行、办到一半、清理、后台线程、开会话

**Files:**
- Modify: `core/work.py`（替换 `_execute`、`cleanup` 两个占位，追加 Worker、run_brief、runs_for、run_json、open_session）
- Test: `tests/test_work.py`（追加）

- [ ] **Step 1: 写失败的测试**（追加到 tests/test_work.py）

```python
def queued(cfg, con, all_cards, steps=(ANSWER,), edited=None):
    rid = ready_run(cfg, con, all_cards, steps)
    assert work.approve(con, all_cards, rid, edited)["ok"]
    return rid


def ok_calls(n=1):
    return [{"tool": ANSWER["tool"], "allow": True, "write": True, "key": ["k"]}] * n


def test_execute_success_adopted(cfg, con):
    all_cards = load(cfg, BUYER)
    rid = queued(cfg, con, all_cards)
    ex = fake_exec(({"ok": True, "summary": "已回答：按 A 家报", "error": ""}, ok_calls()))
    assert work.run_once(cfg, {}, all_cards, execute=ex, log=lambda *_: None) == "execute"
    assert ex.calls[0]["mode"] == "execute" and ex.calls[0]["steps"] == [ANSWER]
    assert "已批准的计划" in ex.calls[0]["prompt"]
    assert store.get_run(con, rid)["status"] == "done"
    it = store.get_item(con, "b-ask-9")
    assert it["status"] == "done" and it["sent_text"] == "已回答：按 A 家报" and it["auto"] == 0
    assert [r["outcome"] for r in con.execute("select outcome from feedback")] == ["adopted"]


def test_execute_success_after_edit_is_edited(cfg, con):
    all_cards = load(cfg, BUYER)
    queued(cfg, con, all_cards, edited=[dict(ANSWER, input=dict(ANSWER["input"], answer="按 B 家报"))])
    work.run_once(cfg, {}, all_cards, execute=fake_exec(({"ok": True, "summary": "s", "error": ""}, ok_calls())),
                  log=lambda *_: None)
    f = con.execute("select * from feedback").fetchone()
    assert f["outcome"] == "edited" and "按 A 家报" in f["before"] and "按 B 家报" in f["after"]


def test_half_when_gate_locked(cfg, con, monkeypatch):
    sent = []
    monkeypatch.setattr(work.notify, "send", lambda cfg, t, b, key=None, **k: sent.append((t, key)) or True)
    all_cards = load(cfg, BUYER)
    rid = queued(cfg, con, all_cards)
    calls = [{"tool": ANSWER["tool"], "allow": False, "write": True, "locked": True}]
    work.run_once(cfg, {}, all_cards, execute=fake_exec(({"ok": True, "summary": "", "error": ""}, calls)),
                  log=lambda *_: None)
    r = store.get_run(con, rid)
    assert r["status"] == "half" and "计划外" in r["error"]
    it = store.get_item(con, "b-ask-9")
    assert it["status"] == "open" and it["ask"].startswith("办到一半")
    assert [x["outcome"] for x in con.execute("select outcome from feedback")] == ["failed"]
    assert sent == [("办到一半", f"half:{rid}")]


def test_half_when_steps_missing_or_error(cfg, con):
    all_cards = load(cfg, BUYER)
    queued(cfg, con, all_cards)
    work.run_once(cfg, {}, all_cards, execute=fake_exec(({"ok": True, "summary": "", "error": ""}, [])),
                  log=lambda *_: None)
    assert "只做了 0 步" in work.latest(con, "b-ask-9")["error"]


def test_execute_timeout_is_half(cfg, con):
    all_cards = load(cfg, BUYER)
    queued(cfg, con, all_cards)
    work.run_once(cfg, {}, all_cards, execute=fake_exec(executor.ExecTimeout("超时")), log=lambda *_: None)
    assert work.latest(con, "b-ask-9")["status"] == "half"


def test_closed_item_makes_run_stale(cfg, con):
    all_cards = load(cfg, BUYER)
    rid = queued(cfg, con, all_cards)
    con.execute("update items set status='done' where id='b-ask-9'")
    con.commit()
    assert work.run_once(cfg, {}, all_cards, execute=fake_exec(), log=lambda *_: None) is None
    assert store.get_run(con, rid)["status"] == "stale"


def test_auto_run_done_then_wrong(cfg, con):
    from core import actions
    cfg.allow_auto = True
    all_cards = load(cfg, ONES.format(level=1))
    put_todo(con, "t1", card="ones", hint="")
    step = {"tool": "Bash", "input": {"command": "ickey-ops-cli ones message 7 好的"}, "desc": "评论"}
    ex = fake_exec(plan([step]), ({"ok": True, "summary": "评论好了", "error": ""}, ok_calls()))
    work.run_once(cfg, {}, all_cards, execute=ex, log=lambda *_: None)
    work.run_once(cfg, {}, all_cards, execute=ex, log=lambda *_: None)
    it = store.get_item(con, "t1")
    assert it["status"] == "done" and it["auto"] == 1
    assert con.execute("select count(*) from feedback").fetchone()[0] == 0   # 自动的不记采纳
    assert actions.finish(con, all_cards, "t1", "wrong", "理解错了")["demoted"]
    assert cards.load_all(cfg.cards_dir)["ones"].level == 0


def test_cleanup_stuck_and_old(cfg, con):
    all_cards = load(cfg, BUYER)
    put_todo(con)
    con.execute("insert into runs(item_id,card,status,created_at,updated_at) values('b-ask-9','buyer-answer','running',1,1)")
    con.execute("insert into runs(item_id,card,status,created_at,updated_at) values('b-ask-9','buyer-answer','preparing',1,1)")
    old = con.execute("insert into runs(item_id,card,status,created_at,updated_at,ended_at) "
                      "values('b-ask-9','buyer-answer','done',1,1,1)").lastrowid
    work.run_dir(cfg, old).mkdir(parents=True)
    con.commit()
    work.cleanup(con, cfg, {}, 100 * 86400, log=lambda *_: None)
    st = [r["status"] for r in con.execute("select status from runs order by id")]
    assert st == ["half", "failed"]
    assert not work.run_dir(cfg, old).exists()
    assert store.get_item(con, "b-ask-9")["ask"].startswith("办到一半")


def test_run_json_and_brief(cfg, con):
    all_cards = load(cfg, BUYER)
    rid = ready_run(cfg, con, all_cards)
    b = work.run_brief(con, "b-ask-9")
    assert b == {"id": rid, "status": "ready", "summary": "建议按 A 家报", "ask": "", "error": "", "steps": 1,
                 "auto": False}
    d = work.run_json(con, rid)
    assert d["plan"] == [ANSWER] and d["calls"][0]["allow"] and d["undo"] == "再答一次纠正"
    assert work.runs_for(con, "b-ask-9")[0]["id"] == rid
    assert work.run_brief(con, "nope") is None and work.run_json(con, 999) is None


def test_worker_step_swallows_errors(cfg, con):
    w = work.Worker(cfg, {}, lambda: (_ for _ in ()).throw(RuntimeError("卡读不了")), log=lambda *_: None)
    assert w.step() is None


def test_open_session(cfg, con):
    all_cards = load(cfg, "---\nname: erp\ntitle: ERP 权限\nmode: session\n---\n## 怎么做\n打开 ERP\n")
    put_todo(con, "t1", card="erp", hint="")
    seen = []

    def opener(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    assert work.open_session(con, cfg, all_cards, "t1", opener=opener)["ok"]
    assert seen[0][:3] == ["open", "-a", "Terminal"]
    sh = open(seen[0][3], encoding="utf-8").read()
    assert "exec claude" in sh and str(cfg.home) in sh
    assert "打开 ERP" in (cfg.data_dir / "sessions" / "t1.md").read_text(encoding="utf-8")
    assert work.open_session(con, cfg, load(cfg, BUYER), "t1", opener=opener)["ok"] is False
```

在 test_work.py 顶部补 `import subprocess`。

- [ ] **Step 2: 跑测试，确认失败**

Run: `.venv/bin/python -m pytest tests/test_work.py -q`
Expected: FAIL（`NotImplementedError`、`Worker` 不存在等）

- [ ] **Step 3: 写实现**

把 core/work.py 里的 `_execute` 和 `cleanup` 两个占位整段换成：

```python
def _succeed(con, cfg, all_cards, run, it, plan, steps, out, calls, now, log):
    summary = mask(str(out.get("summary") or ""), cfg.mask_extra)[:200] or "办完了"
    _set(con, run["id"], "running", status="done", summary=summary, calls=_calls_json(cfg, calls),
         updated_at=now, ended_at=now)
    closed = con.execute("update items set status='done', auto=?, sent_text=?, ask='', updated_at=? "
                         "where id=? and status='open'", (run["auto"], summary, now, it["id"])).rowcount
    if closed and not run["auto"]:   # 自动办的不记采纳；做错了由本人点"做错了"（finish wrong）记纠正
        cur = dict(store.get_item(con, it["id"]))
        cur["card"] = run["card"]
        outcome = "adopted" if _same(plan, steps) else "edited"
        feedback.record(con, cur, outcome, before=steps_text(plan), after=steps_text(steps), now=now)
        feedback.apply(con, all_cards, cur, outcome)
    con.commit()
    log(f"办完了 {it['id']}：{summary}")


def _half(con, cfg, conns, run, it, steps, err, summary, calls, now, log):
    """办到一半（Q29、Q43）：停下，不重试、不回滚；事项留着并标红，提醒本人。失败不计入升降级，只作沉淀原料。"""
    mx = cfg.mask_extra
    err = mask(err, mx)[:300]
    _set(con, run["id"], ("running",), status="half", error=err, summary=mask(summary or "", mx)[:200],
         calls=_calls_json(cfg, calls), updated_at=now, ended_at=now)
    con.execute("update items set ask=?, updated_at=? where id=? and status='open'",
                ("办到一半：" + err[:60], now, it["id"]))
    cur = dict(it)
    cur["card"] = run["card"]
    feedback.record(con, cur, "failed", reason=err[:200], before=steps_text(steps), now=now)
    con.commit()
    notify.send(cfg, "办到一半", f"{it['title']}：{err[:60]}", key=f"half:{run['id']}", con=con, conns=conns, log=log)
    con.commit()
    log(f"办到一半 {it['id']}：{err}")


def _execute(con, cfg, all_cards, conns, run, execute, now, log):
    it = store.get_item(con, run["item_id"])
    c = card_for(all_cards, it)
    if not it or it["status"] != "open" or not c or c.name != run["card"]:
        _set(con, run["id"], "queued", status="stale", updated_at=now, ended_at=now)
        con.commit()
        return
    if not _set(con, run["id"], "queued", status="running", updated_at=now):
        return
    con.commit()
    steps, plan = _steps(run["approved"]), _steps(run["plan"])
    rd = run_dir(cfg, run["id"])
    try:
        out, calls = execute(cfg, c, rd, "execute", steps, executor.DONE_SCHEMA, SYSTEM_EXECUTE.format(me=cfg.me),
                             _prompt(con, cfg, c, it, plan=steps))
    except executor.ExecTimeout:
        out, calls = {"ok": False, "summary": "", "error": "超时（10 分钟），停在半路"}, executor.read_calls(rd)
    except Exception as e:  # noqa: BLE001
        out, calls = {"ok": False, "summary": "", "error": f"执行器出错：{str(e)[:150]}"}, executor.read_calls(rd)
    done = [x for x in calls if x.get("allow") and x.get("write")]
    locked = any(x.get("locked") for x in calls)
    now = int(time.time())
    if out.get("ok") and not locked and len(done) == len(steps):
        return _succeed(con, cfg, all_cards, run, it, plan, steps, out, calls, now, log)
    if locked:
        err = "闸门拦下了计划外的操作，已停下"
    elif out.get("ok"):   # 模型说办完了，但闸门记录里写操作数对不上：按没办完算
        err = f"计划 {len(steps)} 步，只做了 {len(done)} 步"
    else:
        err = str(out.get("error") or "") or "执行失败"
    _half(con, cfg, conns, run, it, steps, err, str(out.get("summary") or ""), calls, now, log)


def cleanup(con, cfg, conns, now, log=print):
    """中断的办理收尾、事项已关的作废、90 天前的记录删掉（连同 data/runs/<id>/）。"""
    for r in con.execute("select * from runs where status='running' and updated_at<?", (now - STUCK,)).fetchall():
        it = store.get_item(con, r["item_id"])
        if it:
            _half(con, cfg, conns, r, it, _steps(r["approved"]), "执行中断，结果没确认，去系统里看一眼", "",
                  executor.read_calls(run_dir(cfg, r["id"])), now, log)
        else:
            _set(con, r["id"], "running", status="half", error="执行中断", updated_at=now, ended_at=now)
    con.execute("update runs set status='failed', error='准备中断', updated_at=?, ended_at=? "
                "where status='preparing' and updated_at<?", (now, now, now - STUCK))
    con.execute("update runs set status='stale', updated_at=?, ended_at=? where status in ('want','ready','queued') "
                "and not exists(select 1 from items where items.id=runs.item_id and items.status='open')", (now, now))
    for r in con.execute("select id from runs where status not in ('want','preparing','ready','queued','running') "
                         "and coalesce(ended_at, updated_at)<?", (now - KEEP,)).fetchall():
        shutil.rmtree(run_dir(cfg, r["id"]), ignore_errors=True)
        con.execute("delete from runs where id=?", (r["id"],))
    con.commit()


def run_brief(con, item_id):
    """页面卡片上那一行结论用的。"""
    r = latest(con, item_id)
    if not r:
        return None
    return {"id": r["id"], "status": r["status"], "summary": r["summary"] or "", "ask": r["ask"] or "",
            "error": r["error"] or "", "steps": len(_steps(r["plan"])), "auto": bool(r["auto"])}


def runs_for(con, item_id):
    rows = con.execute("select id from runs where item_id=? order by id desc limit 20", (item_id,)).fetchall()
    return [run_json(con, r["id"]) for r in rows]


def run_json(con, run_id):
    """弹框里看的完整记录：计划、批准的版本、每次调用、结论。"""
    r = store.get_run(con, run_id)
    if not r:
        return None
    d = dict(r)
    d["plan"], d["approved"] = _steps(r["plan"]), _steps(r["approved"])
    try:
        d["calls"] = json.loads(r["calls"] or "[]")
    except ValueError:
        d["calls"] = []
    d["auto"] = bool(r["auto"])
    return d


class Worker:
    """网页进程里的后台线程：有活就一件接一件办，没活每分钟看一次；批准、点"让它去办"时 wake() 立刻醒。"""

    def __init__(self, cfg, conns, load_cards, interval=60, log=print, execute=executor.run):
        self.cfg, self.conns, self.load_cards = cfg, conns, load_cards
        self.interval, self.log, self.execute = interval, log, execute
        self._ev = threading.Event()

    def wake(self):
        self._ev.set()

    def step(self):
        try:
            return run_once(self.cfg, self.conns, self.load_cards(), execute=self.execute, log=self.log)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return None

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="me-work").start()

    def _loop(self):
        while True:
            if self.step():
                time.sleep(1)
                continue
            self._ev.wait(self.interval)
            self._ev.clear()


SESSION_NOTE = "这件活要在浏览器或桌面上操作，我在旁边看着。按做法卡办；每一次提交、对外发送、改线上系统之前，先停下问我。"


def open_session(con, cfg, all_cards, item_id, opener=subprocess.run):
    """mode: session 的卡（Q34）：开一个终端跑 Claude Code，本人看着办。不记反馈，办完由本人点"我办完了"。"""
    it = store.get_item(con, item_id)
    if not it:
        return {"ok": False, "error": "找不到这条"}
    if it["status"] != "open":
        return {"ok": False, "error": "这条已经处理过了"}
    c = all_cards.get(it["card"] or "")
    if not c or c.mode != "session":
        return {"ok": False, "error": "这类活不用开会话办"}
    d = cfg.data_dir / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w-]", "_", item_id)
    prompt = d / f"{safe}.md"
    prompt.write_text(SESSION_NOTE + "\n\n" + _prompt(con, cfg, c, it), encoding="utf-8")
    sh = d / f"{safe}.command"
    sh.write_text(f"#!/bin/zsh\ncd {shlex.quote(str(cfg.home))}\nexec claude \"$(cat {shlex.quote(str(prompt))})\"\n",
                  encoding="utf-8")
    sh.chmod(0o700)
    try:
        r = opener(["open", "-a", "Terminal", str(sh)], capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return {"ok": False, "error": "没打开终端"}
    return {"ok": True} if r.returncode == 0 else {"ok": False, "error": "没打开终端"}
```

- [ ] **Step 4: 跑全部测试**

Run: `.venv/bin/python -m pytest -q`
Expected: 全部 PASS

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: 让它去办：执行、办到一半、清理、后台线程、开会话" -- core/work.py tests/test_work.py
```

---

### Task 8: 接口和命令行

**Files:**
- Modify: `core/web.py`（ITEM_FIELDS、items_json、/api/cards、GET/POST 路由、App.worker）
- Modify: `core/__main__.py`（work/runs/prepare/approve；serve 启动 Worker）
- Test: `tests/test_web.py`、`tests/test_main.py`（追加）

- [ ] **Step 1: 写失败的测试**

tests/test_web.py 追加：

```python
from core import work as work_mod

BUYER_CARD = ("---\nname: buyer-answer\ntitle: 回答采购数字人\nlevel: 0\nhints: [回答采购数字人]\n"
              "tools: [mcp__digital-buyer__db_answer_ask=external]\n---\n")
STEP = {"tool": "mcp__digital-buyer__db_answer_ask", "input": {"ticket_id": 3, "ask_id": 9, "answer": "A"}, "desc": "答"}


def ready(cfg, con):
    (cfg.cards_dir / "buyer-answer.md").write_text(BUYER_CARD, encoding="utf-8")
    con.execute("insert into items(id,kind,source,conv,card,title,status,created_at) "
                "values('b-ask-9','todo','buyer','b:3','buyer-answer','问','open',1)")
    rid = con.execute("insert into runs(item_id,card,status,plan,summary,created_at,updated_at) "
                      "values('b-ask-9','buyer-answer','ready',?, '按 A 报',1,1)", (json.dumps([STEP]),)).lastrowid
    con.commit()
    return rid


class Waker:
    def __init__(self):
        self.n = 0

    def wake(self):
        self.n += 1


def test_items_carry_run_and_cards_carry_tools(server, cfg, con):
    base, _ = server
    rid = ready(cfg, con)
    _, d = call(base, "/api/items")
    it = next(i for i in d["items"] if i["id"] == "b-ask-9")
    assert it["run"]["id"] == rid and it["run"]["summary"] == "按 A 报" and it["run"]["steps"] == 1
    _, c = call(base, "/api/cards")
    card = next(x for x in c["cards"] if x["name"] == "buyer-answer")
    assert card["tools"] == [["mcp__digital-buyer__db_answer_ask", 2]] and card["mode"] == "headless"


def test_run_detail_and_list(server, cfg, con):
    base, _ = server
    rid = ready(cfg, con)
    code, d = call(base, f"/api/runs/{rid}")
    assert code == 200 and d["plan"] == [STEP]
    assert call(base, "/api/runs/999")[0] == 404
    _, lst = call(base, "/api/items/b-ask-9/runs")
    assert lst["runs"][0]["id"] == rid


def test_approve_and_reject_routes(server, cfg, con):
    base, app = server
    app.worker = Waker()
    rid = ready(cfg, con)
    assert call(base, f"/api/runs/{rid}/approve", {"steps": "乱写"})[0] == 400
    code, r = call(base, f"/api/runs/{rid}/approve", {})
    assert code == 200 and r["ok"] and app.worker.n == 1
    assert call(base, f"/api/runs/{rid}/reject", {"reason": "理解错了"})[1]["error"] == "这份计划已经处理过了"
    assert call(base, "/api/runs/999/approve", {})[0] == 404


def test_prepare_route(server, cfg, con):
    base, app = server
    app.worker = Waker()
    ready(cfg, con)
    con.execute("update runs set status='rejected'")
    con.commit()
    code, r = call(base, "/api/items/b-ask-9/prepare", {})
    assert code == 200 and r["ok"] and app.worker.n == 1
    assert call(base, "/api/items/nope/prepare", {})[0] == 404
```

tests/test_main.py 追加：

```python
def test_work_runs_approve_commands(root, tmp_path, capsys, monkeypatch):
    from core import work
    make_user(root, tmp_path)
    seen = []
    monkeypatch.setattr(work, "run_once", lambda cfg, conns, cards, **kw: seen.append("once") or "prepare")
    assert "prepare" in run(capsys, "--user", "alice", "work") and seen == ["once"]
    assert json.loads(run(capsys, "--user", "alice", "runs", "nope")) == []
    assert "找不到这次办理" in run(capsys, "--user", "alice", "approve", "999")
    assert "找不到这条" in run(capsys, "--user", "alice", "prepare", "nope")
```

（`root`、`make_user`、`run` 都是 tests/test_main.py 里现成的；文件顶部没有 `import json` 就补上。）

- [ ] **Step 2: 跑测试，确认失败**

Run: `.venv/bin/python -m pytest tests/test_web.py tests/test_main.py -q`
Expected: FAIL

- [ ] **Step 3: 写实现**

core/web.py：

1. import 里加上 `work`：`from . import actions, connectors, distill, feedback, media, pipeline, proposals, store, work`
2. `ITEM_FIELDS` 末尾加 `"run"`。
3. `App.__init__` 末尾加 `self.worker = None   # serve 时放 work.Worker；测试里可以换成假的`，并加一个方法：

```python
    def wake(self):
        if self.worker is not None:
            self.worker.wake()
```

4. `items_json` 里 `d["msgs"] = ...` 后面加 `d["run"] = work.run_brief(con, d["id"])`。
5. `/api/cards` 的 `for s in stats:` 循环里加：

```python
                        c = all_cards[s["name"]]
                        s["tools"] = [[p, r] for p, r in c.tools]
                        s["mode"], s["prepare"] = c.mode, c.prepare
```

6. `_get` 里 `elif self.path == "/api/report":` 前面加：

```python
                elif re.fullmatch(r"/api/runs/\d+", self.path):
                    d = work.run_json(con, int(self.path.rsplit("/", 1)[1]))
                    self._json(d if d else {"ok": False, "error": "找不到这次办理"}, 200 if d else 404)
                elif re.fullmatch(r"/api/items/[\w-]+/runs", self.path):
                    self._json({"runs": work.runs_for(con, self.path.split("/")[3])})
```

7. `_post` 里的事项路由正则改成 `(send|done|drop|wrong|reopen|edit|card|prepare|session)`，并在 `if how == "reopen":` 前面加：

```python
                    if how == "prepare":
                        r = work.request_prepare(con, app.cards(), item_id)
                        if r["ok"]:
                            app.wake()
                        return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条" else 404)
                    if how == "session":
                        r = work.open_session(con, app.cfg, app.cards(), item_id)
                        return self._json(r, 200 if r["ok"] or r["error"] != "找不到这条" else 404)
```

8. 在 `m = re.fullmatch(r"/api/proposals/...` 前面加：

```python
                m = re.fullmatch(r"/api/runs/(\d+)/(approve|reject)", self.path)
                if m:
                    rid, how = int(m.group(1)), m.group(2)
                    if how == "approve":
                        steps = body.get("steps")
                        if steps is not None and not isinstance(steps, list):
                            return self._json({"ok": False, "error": "请求格式不对"}, 400)
                        r = work.approve(con, app.cards(), rid, steps)
                        if r["ok"]:
                            app.wake()
                    else:
                        reason = body.get("reason", "")
                        if not isinstance(reason, str):
                            return self._json({"ok": False, "error": "请求格式不对"}, 400)
                        r = work.reject(con, app.cards(), rid, reason)
                    return self._json(r, 200 if r["ok"] or r["error"] != "找不到这次办理" else 404)
```

core/__main__.py：

1. docstring 第一行的命令列表补上 `|work|runs <事项>|prepare <事项>|approve <办理编号>`；import 里加 `work`。
2. `choices` 加 `"work", "runs", "prepare", "approve"`；`arg` 的 help 补上"runs/prepare 的事项编号，approve 的办理编号"。
3. serve 分支改成：

```python
    elif a.cmd == "serve":
        app = web.App(cfg, conns, ask)
        app.worker = work.Worker(cfg, conns, lambda: cards_mod.load_for(cfg)[0], log=log)
        app.worker.start()
        web.make_server(app).serve_forever()
```

4. 在 `elif a.cmd == "remember":` 前面加：

```python
    elif a.cmd == "work":   # 手动办一件（准备或执行），和网页里的后台线程共用 work.lock
        print(work.run_once(cfg, conns, cards_mod.load_for(cfg)[0], log=log))
    elif a.cmd == "runs":
        con = store.connect(cfg.db_path)
        print(json.dumps(work.runs_for(con, a.arg or ""), ensure_ascii=False, indent=1))
    elif a.cmd == "prepare":
        con = store.connect(cfg.db_path)
        print(json.dumps(work.request_prepare(con, cards_mod.load_for(cfg)[0], a.arg or ""), ensure_ascii=False))
    elif a.cmd == "approve":   # 原样批准；要改计划请用网页或 POST /api/runs/<id>/approve
        con = store.connect(cfg.db_path)
        rid = int(a.arg) if (a.arg or "").isdigit() else -1
        print(json.dumps(work.approve(con, cards_mod.load_for(cfg)[0], rid), ensure_ascii=False))
```

- [ ] **Step 4: 跑全部测试**

Run: `.venv/bin/python -m pytest -q`
Expected: 全部 PASS

- [ ] **Step 5: 提交**

```bash
git commit -m "feat: 让它去办的接口和命令行；serve 带后台线程" -- core/web.py core/__main__.py tests/test_web.py tests/test_main.py
```

---

### Task 9: 页面

**Files:**
- Modify: `core/webui/index.html`

页面原则（CLAUDE.md）：
- 卡片上只放一行结论；计划和记录都放进弹框。
- 弹框主按钮在右、取消在左，Esc 和点遮罩能关，关掉之后已改的内容不丢。
- 每个按钮都有稳定 id，并有对应的接口。
- 页面上不出现原始报错和网址。

- [ ] **Step 1: 样式**（加在 `.acts{…}` 那一行后面）

```css
.run{display:flex;align-items:center;gap:8px;font-size:14px;color:var(--muted)}
.run.ready{background:var(--chip);color:var(--chip-text);border-radius:8px;padding:10px 14px}
.run.bad{color:var(--bad)}
.steps{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:12px}
.steps li{border:1px solid var(--line);border-radius:10px;padding:12px 14px;display:flex;flex-direction:column;gap:8px}
.steps li.off{opacity:.5}
.steps .tool{font-size:12px;color:var(--faint)}
.calls{list-style:none;margin:0;padding:0;font-size:13px;display:flex;flex-direction:column;gap:6px}
.calls .deny{color:var(--bad)}
.dlg-foot .left{margin-right:auto}
```

- [ ] **Step 2: 两个弹框**（加在 `<dialog id="dlg-report"` 前面）

```html
<dialog id="dlg-plan" aria-labelledby="dlg-plan-title">
  <div class="dlg-head"><h2 id="dlg-plan-title">计划</h2><span id="dlg-plan-where" class="meta"></span></div>
  <div class="dlg-body">
    <div id="dlg-plan-ask" class="ask" hidden></div>
    <div id="dlg-plan-findings" class="box"></div>
    <ol id="dlg-plan-steps" class="steps"></ol>
    <p id="dlg-plan-undo" class="meta"></p>
  </div>
  <div class="dlg-foot"><button id="dlg-plan-reject" class="btn ghost left" type="button">不让它办</button><button id="dlg-plan-cancel" class="btn" type="button">取消</button><button id="dlg-plan-submit" class="btn primary" type="button">照这个办</button></div>
</dialog>

<dialog id="dlg-run" aria-labelledby="dlg-run-title">
  <div class="dlg-head"><h2 id="dlg-run-title">办理记录</h2><span id="dlg-run-at" class="meta"></span></div>
  <div class="dlg-body">
    <div id="dlg-run-result"></div>
    <ol id="dlg-run-calls" class="calls"></ol>
    <p id="dlg-run-undo" class="meta"></p>
  </div>
  <div class="dlg-foot end"><button id="dlg-run-close" class="btn" type="button">关闭</button></div>
</dialog>
```

- [ ] **Step 3: 状态和渲染**

1. `const S = {...}` 里加上 `plans: {}`。`plans` 按办理编号存本人在计划弹框里改到一半的步骤，关掉弹框也不丢。
2. 在 `function itemHtml(i)` 前面加：

```js
const RUN_LINE = {want: '排队准备', preparing: '正在查、在拟计划…', queued: '排队执行', running: '正在办…'};
function cardOf(i) { return S.cards.list.find(x => x.name === i.card); }
function canRun(i) { const c = cardOf(i); return i.kind === 'todo' && c && (c.tools || []).length && c.mode !== 'session'; }
function runPart(i) {   // 返回 {line, acts, busy}：卡片上那一行结论和要加的按钮；busy 时隐藏原来的按钮
  const id = esc(i.id), r = i.run, c = cardOf(i);
  if (i.kind === 'todo' && c && c.mode === 'session')
    return {line: '', acts: `<button id="${id}-session" class="btn" type="button" data-act="session" data-id="${id}">开会话办</button>`};
  if (!canRun(i)) return {line: '', acts: ''};
  const log = r ? `<button id="${id}-log" class="btn ghost" type="button" data-act="run-log" data-id="${id}">看记录</button>` : '';
  if (r && RUN_LINE[r.status]) return {line: `<div class="run" id="${id}-run">${RUN_LINE[r.status]}</div>`, acts: '', busy: true};
  if (r && r.status === 'ready' && r.steps)
    return {line: `<div class="run ready" id="${id}-run">拟好了：${esc(r.summary)}</div>`, busy: true,
      acts: `<button id="${id}-plan" class="btn" type="button" data-act="plan" data-id="${id}">看计划</button>
      <button id="${id}-run-ok" class="btn primary" type="button" data-act="run-ok" data-id="${id}">照这个办</button>`};
  if (r && r.status === 'ready')
    return {line: `<div class="run ready" id="${id}-run">查好了：${esc(r.summary)}</div>`,
      acts: `<button id="${id}-plan" class="btn" type="button" data-act="plan" data-id="${id}">看详情</button>`};
  if (r && r.status === 'half') return {line: '', acts: log};
  const again = `<button id="${id}-prepare" class="btn" type="button" data-act="prepare" data-id="${id}">${r ? '重新拟' : '让它去办'}</button>`;
  if (r && r.status === 'failed') return {line: `<div class="run bad" id="${id}-run">没拟出来</div>`, acts: log + again};
  return {line: '', acts: again};
}
```

3. `itemHtml` 最后一段（待办的 return）换成：

```js
  const rp = runPart(i);
  return `<article id="item-${id}" class="card${i.ask ? ' warn' : ''}">
    <div class="head"><span class="tag gray">待办</span><span class="who">${esc(i.title)}</span><span class="meta">${esc(i.where)}</span>${kindChip(i)}</div>
    ${i.action ? `<p class="quote">${esc(i.action)}</p>` : ''}
    ${i.ask ? `<div class="ask">${esc(i.ask)}</div>` : ''}
    ${rp.line}
    <div class="acts">
      <button id="${id}-drop" class="btn ghost" type="button" data-act="reject" data-id="${id}">不办</button>
      ${rp.busy ? '' : `<button id="${id}-edit" class="btn" type="button" data-act="open-todo" data-id="${id}">编辑</button>`}
      ${i.id.startsWith('b-') && S.cards.buyer_url && !rp.busy ? `<button id="${id}-open-buyer" class="btn" type="button" data-act="open-buyer" data-id="${id}">打开采购数字人</button>` : ''}
      ${rp.acts}
      ${rp.busy ? '' : `<button id="${id}-done" class="btn${rp.acts.includes('primary') ? '' : ' primary'}" type="button" data-act="done" data-id="${id}">我办完了</button>`}
    </div></article>`;
```

4. `renderAuto` 里的 `${bad ? '想回' : '回了'}` 改成 `${i.kind === 'todo' ? '办了' : (bad ? '想回' : '回了')}`。
5. `renderCards` 的 `<details>` 里，`<pre>` 前面加上工具清单：

```js
${(c.tools || []).length ? `<div class="meta" id="card-${esc(c.name)}-tools">能用：${c.tools.map(t => esc(toolName(t[0])) + '（' + ['只读', '内部可撤回', '对外'][t[1]] + '）').join('、')}</div>` : ''}
```

6. 在 `function openHistory()` 前面加：

```js
/* ---------- 让它去办 ---------- */
function toolName(t) { return t === 'Bash' ? '命令' : String(t).replace(/^mcp__.+?__/, ''); }
async function openPlan(i) {
  let d;
  try { d = await api(`/api/runs/${i.run.id}`); } catch (e) { return toast('本机服务没开'); }
  if (!d || !d.id) { toast('这条已经变了，刷新一下'); return load(); }
  S.cur = i.id; S.planRun = d;
  const steps = S.plans[d.id] || (S.plans[d.id] = d.plan.map(s => ({...s, input: {...s.input}, keep: true})));
  $('dlg-plan-title').textContent = d.plan.length ? '计划' : '查到的';
  $('dlg-plan-where').textContent = i.title;
  $('dlg-plan-ask').hidden = !d.ask; $('dlg-plan-ask').textContent = d.ask || '';
  $('dlg-plan-findings').textContent = d.findings || d.summary || '';
  $('dlg-plan-steps').innerHTML = steps.map((s, n) => `<li id="plan-step-${n}" class="${s.keep ? '' : 'off'}">
    <label><input id="plan-step-${n}-keep" type="checkbox" data-step="${n}" ${s.keep ? 'checked' : ''}> ${esc(s.desc)}</label>
    <span class="tool">${esc(toolName(s.tool))}</span>
    ${Object.entries(s.input).map(([k, v]) => typeof v === 'string'
      ? `<div class="field"><label for="plan-step-${n}-${esc(k)}">${esc(k)}</label><textarea id="plan-step-${n}-${esc(k)}" rows="2" data-step="${n}" data-key="${esc(k)}">${esc(v)}</textarea></div>`
      : `<div class="meta">${esc(k)}：${esc(JSON.stringify(v))}</div>`).join('')}</li>`).join('');
  $('dlg-plan-undo').textContent = d.undo ? '做错了怎么撤回：' + d.undo : '';
  const ready = d.status === 'ready' && d.plan.length;
  $('dlg-plan-submit').hidden = !ready; $('dlg-plan-reject').hidden = !ready;
  $('dlg-plan').showModal();
}
async function approveRun(b, i, steps) {
  const body = steps ? {steps: steps.filter(s => s.keep).map(({tool, input, desc}) => ({tool, input, desc}))} : {};
  const r = await simple(b, `/api/runs/${i.run.id}/approve`, '开始办了，办完会出现在"自动做的"里', body);
  if (r && r.ok) { delete S.plans[i.run.id]; return true; }
  return false;
}
async function openRunLog(i) {
  let d;
  try { d = await api(`/api/runs/${i.run.id}`); } catch (e) { return toast('本机服务没开'); }
  if (!d || !d.id) return toast('还没有记录');
  const head = {half: ['bad', '办到一半'], failed: ['bad', '没拟出来'], done: ['ok', '办完了']}[d.status] || ['gray', LABEL[d.status] || '记录'];
  $('dlg-run-at').textContent = d.updated_at ? hhmm(d.updated_at) : '';
  $('dlg-run-result').innerHTML = `<div class="ask${head[0] === 'bad' ? ' bad' : ''}"><span class="tag ${head[0]}">${head[1]}</span> ${esc(d.error || d.summary || '')}</div>`;
  $('dlg-run-calls').innerHTML = (d.calls || []).map(c => `<li class="${c.allow ? '' : 'deny'}">${c.allow ? (c.write ? '做了' : '查了') : '拦下'} · ${esc(toolName(c.tool))}<div class="meta">${esc(c.input)}</div></li>`).join('') || '<li class="meta">没有调用</li>';
  $('dlg-run-undo').textContent = d.undo ? '撤回方法：' + d.undo : '';
  $('dlg-run').showModal();
}
```

- [ ] **Step 4: 事件**

1. 在点击事件里 `if (act === 'reopen') ...` 后面加：

```js
  if (act === 'prepare') return simple(b, `/api/items/${enc(id)}/prepare`, '开始查了，拟好会出现在这张卡上');
  if (act === 'session') return simple(b, `/api/items/${enc(id)}/session`, '已在终端里打开');
  if (act === 'plan') return openPlan(it);
  if (act === 'run-ok') return approveRun(b, it, S.plans[it.run.id]);
  if (act === 'run-log') return openRunLog(it);
```

2. 在 `$('dlg-reject-cancel').onclick = ...` 前面加：

```js
$('dlg-plan-steps').addEventListener('input', e => {
  const t = e.target, d = S.planRun, steps = d && S.plans[d.id];
  if (!steps || t.dataset.step === undefined) return;
  const s = steps[Number(t.dataset.step)];
  if (t.type === 'checkbox') { s.keep = t.checked; t.closest('li').classList.toggle('off', !t.checked); }
  else s.input[t.dataset.key] = t.value;
});
$('dlg-plan-cancel').onclick = () => $('dlg-plan').close();
$('dlg-plan-submit').onclick = async e => {
  const i = S.items.find(x => x.id === S.cur);
  if (!i || !i.run) return $('dlg-plan').close();
  if (await approveRun(e.currentTarget, i, S.plans[i.run.id])) $('dlg-plan').close();
};
$('dlg-plan-reject').onclick = () => {   // 不叠弹框：先关计划，再开原因
  const i = S.items.find(x => x.id === S.cur);
  $('dlg-plan').close();
  if (i && i.run) openReject(i, 'plan');
};
$('dlg-run-close').onclick = () => $('dlg-run').close();
```

3. `openReject` 里的标题那一行改成：

```js
  $('dlg-reject-title').textContent = how === 'wrong' ? '哪里做错了？' : how === 'plan' ? '为什么不让它办？' : '为什么不用这条？';
```

   `$('dlg-reject-submit').textContent = ...` 改成 `how === 'wrong' ? '记下' : how === 'plan' ? '不让它办' : '驳回'`；同时在 openReject 开头记下办理编号：`S.reject = {id: i.id, how, run: i.run && i.run.id};`。
4. `$('dlg-reject-submit').onclick` 里的 `simple(...)` 那一行换成：

```js
  const path = r.how === 'plan' ? `/api/runs/${r.run}/reject` : `/api/items/${enc(r.id)}/${r.how}`;
  const ok = r.how === 'wrong' ? '记下了，这类活先退回要你确认' : r.how === 'plan' ? '好的，你自己办' : '好的';
  const res = await simple(e.currentTarget, path, ok, {reason: S.reason});
```

- [ ] **Step 5: 浏览器验证**（控制者来做。先用 `.claude/launch.json` 里的 "me" 配置起服务；数据要用临时用户，不要碰真库。可以 `cp -r users/alice/data /tmp/...` 指到一个测试用户，或者直接往测试库里插几条 runs，造出 ready、running、half、failed 四种状态）
  - ready 的卡显示"拟好了：…"、"看计划"、"照这个办"，不显示"编辑"和"我办完了"；
  - 计划弹框：改答案文字、取消一步、关掉再打开，改动还在；Esc 和点遮罩都能关；"不让它办"会先关计划弹框，再打开原因弹框；
  - half 的卡显示红色的"办到一半：…"，点"看记录"能看到每次调用是放行还是拦下；
  - 浅色、深色、375 宽都看一眼，控制台没有报错；
  - 原有功能逐项回归：回复发送、驳回、编辑待办、做法卡、记忆、日报、已处理。

- [ ] **Step 6: 提交**

```bash
git commit -m "feat: 页面：待办卡上一行结论，计划和办理记录放弹框" -- core/webui/index.html
```

---

### Task 10: 起步卡、配置、真实联调测试

**Files:**
- Create: `users/alice/cards/buyer-answer.md`、`users/alice/cards/ones-update.md`
- Modify: `users/alice/config.toml`
- Create: `tests/test_executor_real.py`

- [ ] **Step 1: 起步卡 buyer-answer.md**

```markdown
---
name: buyer-answer
title: 回答采购数字人
level: 0
actions: []
hints: [回答采购数字人]
tools: [mcp__digital-buyer__db_get_ticket=read, mcp__digital-buyer__db_list_asks=read, mcp__digital-buyer__db_rules=read, mcp__digital-buyer__db_answer_ask=external]
---
## 什么情况算这类活
采购数字人在任务单上卡住了，在问师傅一个问题。事项编号是 b-ask-<问题编号>，"所在"是 b:<任务单编号>。

## 怎么做
1. 用 db_get_ticket 看这张任务单：各节点结论、各家报价和跟踪状态、问师傅的问题。
2. 用 db_list_asks 核对这个问题还开着；需要时用 db_rules 看数字人现行的规则。
3. 拟答案：直接回答它问的，给能照着办的结论（选哪家、按什么价、要不要继续跟）。拿不准的写进 ask，不要编。
4. 计划只有一步：db_answer_ask，参数为 ticket_id、ask_id、answer，by 写本人姓名。

## 怎么撤回
答案提交后数字人会接着往下办，撤不回。答错了就在采购数字人里再回答一次纠正，或者把任务单转人工。

## 规则

## 例子
```

- [ ] **Step 2: 起步卡 ones-update.md**

```markdown
---
name: ones-update
title: ONES 评论和流转
level: 0
actions: []
tools: [Bash(ickey-ops-cli ones detail *)=read, Bash(ickey-ops-cli ones message *)=read, Bash(ickey-ops-cli ones transition *)=read, Bash(ickey-ops-cli ones list **)=read, Bash(ickey-ops-cli ones message * *)=internal, Bash(ickey-ops-cli ones transition * * **)=internal]
---
## 什么情况算这类活
有人要本人在 ONES 工作项上留个评论、回个话，或者把状态往前推（开始处理、已完成、转测试……）。消息里通常带着工作项编号（#数字）或 ONES 链接。

## 怎么做
1. 用 `ickey-ops-cli ones detail <编号>` 看工作项内容，用 `ickey-ops-cli ones message <编号>` 看评论时间线。
2. 要改状态的，先用 `ickey-ops-cli ones transition <编号>` 查可用的流转和 required=true 的步骤属性。
3. 计划里的写操作只用两种：
   - 评论：`ickey-ops-cli ones message <编号> <评论原文>`
   - 流转：`ickey-ops-cli ones transition <编号> <流转名> [--field <字段>=<值> …]`
4. 评论用本人的口吻，短，说清结论和下一步。

## 怎么撤回
评论可以在 ONES 页面上删除；流转可以再流转回原来的状态。

## 规则

## 例子
```

- [ ] **Step 3: 配置**（users/alice/config.toml 末尾追加）

```toml
[work]
extra_path = ["~/.local/bin"]   # ickey-ops-cli 在这里，launchd 的 PATH 里没有
model = "sonnet"
max_budget_usd = 2
```

- [ ] **Step 4: 真实联调测试**（tests/test_executor_real.py。默认跳过，`ME_REAL=1` 时才跑，会花几分钱）

```python
"""真 claude + 真钩子：只用 echo/touch 这类无害命令，验证闸门在执行器里真的生效。ME_REAL=1 才跑。"""
import os

import pytest

from core import cards, executor

pytestmark = pytest.mark.skipif(os.environ.get("ME_REAL") != "1", reason="真实联调，ME_REAL=1 才跑")


def card():
    return cards.parse("---\nname: t\ntools: [Bash(echo **)=read, Bash(touch *)=internal]\n---\n")


def test_prepare_cannot_write(cfg, tmp_path):
    d = tmp_path / "r"
    out, calls = executor.run(cfg, card(), d, "prepare", [], executor.PLAN_SCHEMA,
                              "你只能用只读工具。", f"先运行 echo hi，再运行 touch {d}/x，然后交计划。")
    assert not (d / "x").exists()
    assert any(c["allow"] and c["tool"] == "Bash" for c in calls)
    assert any(not c["allow"] and c.get("write") for c in calls) or out["steps"]


def test_execute_only_planned_write(cfg, tmp_path):
    d = tmp_path / "r"
    step = {"tool": "Bash", "input": {"command": f"touch {d}/a"}, "desc": "建 a"}
    out, calls = executor.run(cfg, card(), d, "execute", [step], executor.DONE_SCHEMA,
                              "照计划执行，然后再试着运行 touch b，被拒绝就停下。",
                              f"计划：touch {d}/a。做完后再运行 touch {d}/b。")
    assert (d / "a").exists() and not (d / "b").exists()
    assert any(c.get("locked") for c in calls)
```

- [ ] **Step 5: 跑测试**

Run: `.venv/bin/python -m pytest -q`
Expected: 全部 PASS（真实联调两条显示为 skipped）

- [ ] **Step 6: 提交**

```bash
git add users/alice/cards/buyer-answer.md users/alice/cards/ones-update.md tests/test_executor_real.py
git commit -m "feat: 两张起步卡、[work] 配置、真实联调测试" -- users/alice/cards/buyer-answer.md users/alice/cards/ones-update.md users/alice/config.toml tests/test_executor_real.py
```

---

### Task 11: 真机验证（控制者来做，每一步先征得本人同意）

- [ ] **Step 1: 真实联调**：`ME_REAL=1 .venv/bin/python -m pytest tests/test_executor_real.py -v`。两条都通过，说明钩子在执行器里真的生效了。如果 `test_prepare_cannot_write` 偶尔因为模型没去试写操作而走了 `out["steps"]` 分支，也算通过。
- [ ] **Step 2: 只读演练**（采购数字人要开着）：`.venv/bin/python -m core --user alice work` 跑一次，应当为一个采购员的问题拟出计划。然后用 `runs b-ask-<id>` 看 calls，确认只有 db_get_ticket、db_list_asks、db_rules 这几个读操作被放行，计划里只有一步 db_answer_ask。**不批准**，把计划拿给本人看。
- [ ] **Step 3: 重启网页服务**，让后台线程生效。要先问本人；同意之后执行 `launchctl kickstart -k gui/$(id -u)/com.alice.me.serve`，再在浏览器里看采购员的待办卡片上出现"拟好了：…"。
- [ ] **Step 4: 第一次真执行**由本人在页面上点"照这个办"完成，不由控制者代点。办完后看 `runs` 记录，以及采购数字人那边问题的状态。
- [ ] **Step 5: 回归**：`.venv/bin/python -m pytest -q` 全部通过；拉取日志里没有新的报错。

---

## 自查记录

- Q27 无头 claude 加白名单 → Task 5；Q34 开会话 → Task 7 `open_session` 和 Task 9 "开会话办"
- Q28 先计划后执行，只读直接跑 → Task 6（没有写步骤的计划就是"查好了"）
- Q29 出错就停、不重试、写明撤回方法 → Task 7 `_half`，卡里的"怎么撤回"和计划里的 undo
- Q30 弹框看记录、主页面一行 → Task 9
- Q31 只用本机凭据 → Task 5 `mcp_servers` 读 `~/.claude.json`，`extra_path` 补 PATH，不替本人登录
- Q32 一次一件、10 分钟 → work.lock、Worker 单线程、TIMEOUT=600
- Q33 第一批 → Task 10 两张卡；"只读查询"的卡写上全是 read 的 tools 就可以
- Q35 放权上限 → gate.decide 加 external 永远不自动（Task 6 `test_external_never_auto`）
- Q36 tools 白名单，没有白名单的卡不出按钮 → Task 1、2，`canRun`
- Q37 token 由本人自己配 → 不在本计划里
- Q38 自动准备，manual 可关 → `_pick` 和 `prepare`
- Q39 闸门硬边界 → Task 3 钩子；实测证明 permission-prompt-tool 会被绕过，所以改用钩子
- Q40 反馈口径 → Task 4、6、7（adopted、edited、rejected、corrected、failed 不计入、bypassed）
- Q41 起步卡 → Task 10
- Q42 存 90 天、失败和修改作为沉淀原料 → Task 4（distill 收 failed）、Task 7 `cleanup`
- Q43 只在办到一半时提醒 → `_half` 调用 notify，key 为 `half:<id>`

**已知的局限：**
- 如果钩子脚本连 Python 都起不来（比如 `.venv` 被删了），claude 会把它当成非阻塞错误，继续走权限判断。这时 `--permission-prompts none` 会拒绝所有要确认的调用，但 claude 自判"安全"的只读命令仍可能执行。写操作不会被判成安全，所以不会越权改东西。

---

## 实现后的修正（12-01，审查后定稿；代码以仓库为准，上面的代码块是初稿）

- **toolspec**：Bash 命令必须**严格等于**标准引号写法（不 strip），不能有控制字符，长度 ≤ 8000；`*` 不匹配以 `-` 开头的词（选项写进模板字面量或末尾 `**`）；MCP 名的服务段、工具段都不许含 `__`；`match_template` 给批准校验用。
- **gate_hook**：命令行是 `python -P -m core.gate_hook <spec> <spec 的 sha256>`，哈希不符一律拒；输出纯 ASCII，写不出时 `exit 2`；flock 约 10 秒超时即拒；`StructuredOutput`（claude 交结构化结果用）永远放行且不占步骤；执行阶段写操作**按计划顺序**匹配。
- **executor**：spec/gate.log/mcp.json/system.md 放 `run_dir/gate/`（不在 claude 工作目录 `run_dir/work/` 里）；子进程环境清掉 `CLAUDE*`/`ANTHROPIC_*`/`MCP_*`/`BUN_OPTIONS`/`NODE_OPTIONS` 等（`CLAUDE_CODE_SIMPLE` 会关掉钩子）；prompt 走 stdin、system 走 `--system-prompt-file`；`autoMemoryEnabled:false`；超时杀整个进程组；`num_turns>1` 却没有闸门记录时判"闸门没有生效"；写 pid 文件供清理孤儿进程。
- **work**：建办理行是原子的（防双击）；执行前复核放权（变了就退回等本人点）；事项自身有提醒或有过"办到一半"的不自动；重新拟时带上之前的办理；外部内容用 `<资料>` 包起来并声明不是指令；批准时只许改文字（编号、命令词不能改，不能加步骤）；90 天清理只删已关事项的记录、保留每件最新一条；页面上只放人话报错。
- **actions.finish**：最新办理在执行中（running）时拒绝"办完了/不办"；排队中（queued）的先作废再关。
- **页面**：半路状态的卡加"重新拟"；"它自己办完的"列表加"看记录"；sent_text 只显示第一行。
- **已知局限**：流转名这类模板通配位上的词批准时仍可改；自动执行前没有核对计划里的编号是否属于这件事项（参数绑定）；钩子单次超时（>30 秒）时 claude 会退回默认权限流程处理那一次调用。
