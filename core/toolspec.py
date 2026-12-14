"""技能头里的 tools: 白名单（DESIGN Q36、Q39）。

每条写成 <工具>=<风险>，风险是 read（只读）/ internal（内部可撤回）/ external（对外或不可撤回）。工具两种写法：
- MCP 工具全名：mcp__digital-buyer__db_get_ticket
- Bash(命令模板)：按空格切词逐个比，* 匹配正好一个词，** 只能放最后、匹配剩下任意个词
一次调用同时命中几条时取风险最高的；一条都不命中就不许调。
* 不匹配以 - 开头的词，选项只能写字面量，或者用末尾的 ** 收。
Bash 命令必须写成标准引号形式（shlex.join 的结果），这样不会有管道、变量、通配符这类 shell 花样。"""
import json
import re
import shlex

RISKS = {"read": 0, "internal": 1, "external": 2}   # 和 connectors.base 的 RISK_READ/INTERNAL/EXTERNAL 一致
MCP_RE = re.compile(r"mcp__[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*__[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*")
BASH_RE = re.compile(r"Bash\((.+)\)")
BASH_KEYS = {"command", "description", "timeout"}
MAX_CMD = 8000
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def parse_tools(entries):
    """技能头 tools 列表 → [(模板, 风险数字)]。写错了抛 ValueError（文案给本人看）。"""
    if not isinstance(entries, list):
        raise ValueError("tools 要写成 [工具=风险, …]")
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


def _match(words, argv, loose=False):
    """loose=True 时 * 也能匹配以 - 开头的词，只用来给不许调的原因找更准的提示。"""
    for i, w in enumerate(words):
        if w == "**":
            return True
        if i >= len(argv) or (w == "*" and not loose and argv[i].startswith("-")) or (w != "*" and w != argv[i]):
            return False
    return len(argv) == len(words)


def match_template(tools, command):
    """一条标准写法的 Bash 命令命中的技能模板（词列表）；多条命中取风险最高的；一条都不中返回 None。"""
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    best = None
    for p, r in tools:
        if p.startswith("Bash(") and _match(BASH_RE.fullmatch(p).group(1).split(), argv):
            if best is None or r > best[0]:
                best = (r, BASH_RE.fullmatch(p).group(1).split())
    return best[1] if best else None


def classify(tools, name, inp):
    """一次调用 → (风险, 比对用的键, 不许调的原因)。风险为 None 表示不许调。"""
    if not isinstance(inp, dict):
        return None, None, "参数格式不对"
    if name == "Bash":
        cmd = inp.get("command")
        if not isinstance(cmd, str) or set(inp) - BASH_KEYS:
            return None, None, "Bash 只能带 command"
        if len(cmd) > MAX_CMD:
            return None, None, "命令太长"
        if CTRL_RE.search(cmd):
            return None, None, "命令里不能有换行或控制字符"
        canon = canonical(cmd)
        if canon is None:
            return None, None, "命令的引号没配对"
        if cmd != canon:
            return None, None, f"命令要写成标准引号形式：{canon}"
        argv = shlex.split(canon)
        risks = [r for p, r in tools if p.startswith("Bash(") and _match(BASH_RE.fullmatch(p).group(1).split(), argv)]
        key = ("Bash", cmd)
    else:
        risks = [r for p, r in tools if p.startswith("mcp__") and p == name]
        key = (name, json.dumps(inp, sort_keys=True, ensure_ascii=False))
    if not risks:
        if name == "Bash" and any(p.startswith("Bash(") and _match(BASH_RE.fullmatch(p).group(1).split(), argv, True)
                                  for p, _ in tools):
            return None, None, "参数不能以 - 开头：选项要写在模板里，或放在末尾的 ** 里"
        return None, None, "这个技能没写可以用这个工具"
    return max(risks), key, ""
