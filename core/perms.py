"""权限（docs/ALWAYS-ON.md 5.1–5.4）：办理对话每一次工具调用都过这里，由 talk.Manager.gate（进程内 PreToolUse 回调）调用。

规则是每人一份的文件 users/<人>/claude/permissions.json，写法同 Claude Code 的权限规则：
  allow / ask / deny：如 "Bash(cat:*)"、"WebFetch(domain:erp.ickey.cn)"、"Read(//Users/x/.ssh/**)"、"mcp__ones__get_issue"；
  me 自己加的两种："Browser(site:<网站>)"（在这个网站上操作浏览器）、"Start(<技能>)"（这类活分拣时可以自己开办，原来的放权等级）；
  kinds：本人同意过的「同一类事的同一种动作」（Q49），按类（技能 / 分拣给的提示 / 这件事）分开记，页面「授权」弹框可查可撤。
deny 同时交给框架（每次 run 的 settings），框架自己再拦一遍。

判断顺序（decide）：认不出的工具、后台命令 → 拒绝；deny → 拒绝；
这件事自己的文件夹、记忆、技能说明、浏览器里只看不动 → 放行；allow → 放行；
硬边界（why：碰密钥、动工作台自己、上传文件、对外发布、强推代码）→ 这类事同意过就放行，否则要本人点；ask → 要本人点；
其余交给自动模式自带的安全检查（defer，闸门不表态）。程序的开关和保险 > 规则（5.4）：硬边界不归规则管。

Bash 的只读规则（如 "Bash(cat:*)"）按白名单认：命令、选项都在白名单里，路径都在这件事的文件夹（或记忆、技能目录）里，
变量、通配符、替换、写文件的重定向一律不认，交回自动模式判断。"""
import fnmatch
import hashlib
import json
import os
import re
import shlex
import threading
import time
from urllib.parse import urlsplit

from . import oslib

# ---------- 只看不动的命令（原 core/look.py） ----------
# 命令 → 允许的选项（整词匹配）。不认会写文件、执行程序、跟着软链接走的选项
FLAGS = {
    "ls": r"-[1aAlhtrSdFGpR]+", "pwd": r"", "echo": r"-n", "true": r"", "date": r"", "which": r"-a", "basename": r"", "dirname": r"",
    "cat": r"-[nbset]+", "head": r"-n?\d*|-c\d*", "tail": r"-[nc]?\+?\d*", "wc": r"-[lwcm]+", "file": r"-b", "stat": r"-[xl]",
    "du": r"-[shk]+|-d\d*", "diff": r"-[uqwbi]+", "sort": r"-[nrufV]+|-k\d+", "uniq": r"-[cdui]+", "cut": r"-[dfc]\S*", "tr": r"-[dscC]+",
    "grep": r"-[nirlcvwoEFhHqsI]+|-[ABCm]\d*|--include=[^/]+|--color=never",
    "find": r"-(name|iname|path|type|maxdepth|mindepth|size|mtime|mmin|print|not|o)",
}
NAMES = {"ls", "stat", "which", "basename", "dirname"}   # 只看名字，不看内容
NO_PATH = {"pwd", "echo", "true", "which", "basename", "dirname", "tr"}   # 参数不是路径
NO_ARG = {"uniq", "date"}   # 多写一个参数就会写文件、改时间
GIT = {
    "log": r"-\d+|-n\d*|--(oneline|stat|graph|all|decorate|name-only|name-status|reverse|no-merges)|--(since|until|author|grep|date)=.*",
    "status": r"-s|-b|-sb|--short|--branch|--porcelain", "branch": r"-a|-v|-vv|-r|--show-current"}
TOKEN = re.compile(r"""(?P<ws>[ \t]+)|(?P<null>(?:[12]|&)?>[ \t]*/dev/null(?=[\s;|&]|$)|2>&1(?=[\s;|&]|$))"""
                   r"""|(?P<op>&&|\|\||;|\||\n)|(?P<word>(?:'[^'\n\x00]*'|"[^"$`\\!\n\x00]*"|[\w./:@%+=,~-])+)""")


def split(cmd):
    """拆成一段段命令（词列表）；有看不懂的写法返回 None。"""
    segs, cur, pos, glued = [], [], 0, False
    while pos < len(cmd):
        m = TOKEN.match(cmd, pos)
        if not m:
            return None
        pos = m.end()
        if m["word"] is not None:
            raw = m["word"]
            bare = re.sub(r"'[^']*'|\"[^\"]*\"", "", raw)
            if glued or raw.startswith("=") or ("~" in bare and not (raw.startswith("~/") and bare.count("~") == 1)):
                return None
            w = re.sub(r"'([^']*)'|\"([^\"]*)\"", lambda q: q[1] if q[1] is not None else q[2], raw)
            cur.append(os.path.expanduser(w) if raw.startswith("~/") else w)
            if w.startswith("~") and not raw.startswith("~/"):
                return None
        elif m["op"]:
            if m["op"] == "\n" and not cur:
                continue
            segs.append(cur)
            cur = []
        glued = m["word"] is not None or m["null"] is not None   # 词和词之间必须有空格
    segs.append(cur)
    if len(segs) > 1 and not segs[-1] and cmd.rstrip()[-1:] == ";":
        segs.pop()
    return segs if all(segs) else None


def _git(work, args):
    """只认本人自己的仓库：这件事文件夹里造出来的仓库可能带着会执行的配置。"""
    if not args or args[0] not in GIT or any(os.path.lexists(os.path.join(work, n)) for n in (".git", "HEAD")):
        return ""
    return "free" if all(re.fullmatch(GIT[args[0]], a) for a in args[1:]) else ""


def _one(work, argv, base=None, also=()):
    name, args = argv[0], argv[1:]
    if name == "git":
        return _git(work, args)
    if name not in FLAGS:
        return ""
    if name == "date":
        return "free" if len(args) < 2 and all(a.startswith("+") for a in args) else ""
    if name == "echo":
        return "free"
    paths = []
    for a in args:
        if a.startswith("-") and a != "-":
            if not re.fullmatch(FLAGS[name], a):
                return ""
        else:
            paths.append(a)
    if name in NO_ARG and paths:
        return ""
    if name == "grep":
        paths = paths[1:]   # 第一个是要找的字
    if name in NO_PATH:
        return "free"
    opts = "".join(a for a in args if a.startswith("-") and not a.startswith("--"))
    deep = name in ("find", "du", "diff") or ("R" if name == "ls" else "r") in opts and name in ("ls", "grep")
    root, out = os.path.realpath(work), "free"
    base = os.path.realpath(base or root)
    if not paths and base != root:
        paths = ["."]   # cd 过去以后不写路径：看的就是那个目录
    for p in paths:
        full = os.path.realpath(os.path.join(base, p))
        if _under(full, root):
            continue
        hit = next((os.path.realpath(d) for d in also if d and _under(full, os.path.realpath(d))), None)
        if hit:   # 记忆、技能这类随便看的目录：只看目录里面那段像不像密钥（技能目录本身在 ~/.claude 下）
            if SECRET.search(oslib.posix(os.path.relpath(full, hit))):
                return ""
            continue
        if secret(full) or secret(os.path.join(base, p)):
            return ""
        if deep:
            return ""   # 往外一路翻下去会碰到不该看的
        if name not in NAMES:
            out = "read"
    return out


def _under(p, d):
    return p == d or p.startswith(d + os.sep)


def look(work, cmd, cwd=None, also=(), cd=True, only=None):
    """cd=False：不认 cd（闸门判断「动没动工作台自己」时用，cd 到别处读工作台数据库照旧要问）。
    only：只认这几个命令（规则里开着的只读命令）；不给就按整个白名单。"""
    if not isinstance(cmd, str) or len(cmd) > 4000 or (cwd and os.path.realpath(cwd) != os.path.realpath(work)):
        return ""
    segs = split(cmd.strip())
    if not segs:
        return ""
    base, got = os.path.realpath(work), []
    for s in segs:
        if s[0] == "cd":   # 只认 cd 到一个写死的目录；cd、cd -、带选项的都不认
            if not cd or len(s) != 2 or s[1].startswith("-"):
                return ""
            base = os.path.realpath(os.path.join(base, s[1]))
            continue
        got.append("" if only is not None and s[0] not in only else _one(work, s, base, also))
    return "" if not got or "" in got else "read" if "read" in got else "free"


# ---------- 一次调用算哪种动作（原 core/grants.py） ----------
CHROME = "mcp__claude-in-chrome__"
CHROME_READ = {"tabs_context_mcp", "tabs_create_mcp", "read_page", "get_page_text", "find", "read_console_messages",
               "read_network_requests", "list_connected_browsers"}
CHROME_DO = {"navigate", "computer", "form_input", "javascript_tool", "tabs_close_mcp", "resize_window"}
PW = "mcp__browser__"   # 专用窗口
PW_READ = {"browser_snapshot", "browser_take_screenshot", "browser_find", "browser_console_messages", "browser_network_requests",
           "browser_network_request", "browser_wait_for", "browser_hover"}
PW_DO = {"browser_navigate", "browser_navigate_back", "browser_click", "browser_type", "browser_fill_form", "browser_press_key",
         "browser_select_option", "browser_drag", "browser_handle_dialog", "browser_evaluate", "browser_resize"}
LOOK = {"screenshot", "zoom", "scroll", "scroll_to", "wait", "hover"}   # computer 里只看不动的
SECRET = re.compile(r"(^|/)(\.ssh|\.gnupg|\.aws|\.kube|\.claude|\.claude\.json|\.config|\.netrc|\.npmrc|\.git-credentials|"
                    r"\.env[^/]*|Keychains|LaunchAgents|\.zshrc|\.zshenv|\.zprofile|\.bashrc|\.bash_profile|\.profile|gate)(/|$)"
                    r"|\.(pem|key|p12)$", re.I)
SUB = {"git": 2, "ickey-ops-cli": 3, "npm": 2, "pnpm": 2, "yarn": 2}   # 这些命令按前几个词算一种
GIT_OK = {"add", "commit", "status", "diff", "log", "clone", "fetch", "pull", "checkout", "switch", "branch", "push"}
NPM_OK = {"install", "ci", "test", "build"}
RISKY = re.compile(r"^(-[A-Za-z]*[fD][A-Za-z]*|-c|--(force|delete|mirror|exec|upload-pack|receive-pack|config|prune|hard)\b.*)$")
SENDS = re.compile(r"(^|_)(send|post|reply|publish|invite|delete|create|remove|link|submit)(_|$)")


def secret(path):
    return bool(SECRET.search(oslib.posix(os.path.realpath(os.path.expanduser(str(path or ""))))))


def host(url):
    try:
        u = urlsplit(url if "://" in url else "https://" + url)
        return (u.hostname or "").lower() if u.scheme in ("http", "https") else ""
    except (ValueError, TypeError):
        return ""


def _bash(spec, inp):
    cmd = str(inp.get("command") or "").strip()
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return "", ""
    if "-m core" in cmd or "-m core" in " ".join(argv):   # 工作台自己的命令：每次都问
        return "", ""
    if any(secret(w) for w in re.split(r"[\s'\"=<>|;&()`]+", cmd) if "/" in w or w.startswith((".", "~"))):
        return "", ""
    if look(spec["work"], cmd, spec.get("cwd"), cd=False) == "read":   # 不认 cd：记住的同意别顺带放过 cd 到别处读工作台数据
        return "Read(//**)", "看本机文件"
    n, plain = SUB.get(argv[0] if argv else ""), shlex.join(argv) == cmd
    if n and plain and len(argv) >= n and not any(RISKY.match(a) for a in argv[1:]):
        ok = {"git": GIT_OK, "npm": NPM_OK, "pnpm": NPM_OK, "yarn": NPM_OK}.get(argv[0])
        if not any(w.startswith("-") for w in argv[1:n]) and (ok is None or argv[1] in ok):
            return f"Bash({' '.join(argv[:n])}:*)", "运行 " + " ".join(argv[:n])
    # 其余只认一模一样的命令；命令里带的文件内容变了也重新问（规则末尾记下文件的指纹）
    d, files = hashlib.sha256(), False
    for a in argv:
        p = os.path.join(spec["work"], os.path.expanduser(a))
        if os.path.isfile(p):
            with open(p, "rb") as f:
                d.update(hashlib.sha256(f.read()).digest())
            files = True
    return f"Bash({cmd})" + (f" #文件指纹 {d.hexdigest()[:16]}" if files else ""), "运行这条一样的命令"


def action(spec, tool, inp, tab_host=""):
    """这次调用算哪种动作：(规则, 给本人看的说法)。规则为空表示这种动作不能记住，每次都问（发给公司外、碰密钥、上传文件等）。"""
    if tool in ("Read", "Glob", "Grep"):
        p = inp.get("file_path") if tool == "Read" else inp.get("path") or inp.get("pattern") if tool == "Glob" else inp.get("path")
        p = os.path.realpath(os.path.join(spec["work"], os.path.expanduser(str(p or ""))))
        wide = tool != "Read" and (os.path.expanduser("~") + os.sep).startswith(p.rstrip(os.sep) + os.sep)
        skill = p.startswith(os.path.realpath(os.path.expanduser("~/.claude/skills")) + os.sep) and not re.search(r"/\.env|\.(pem|key|p12)$", p)
        if skill and tool == "Read":   # 技能自带的说明
            return "Read(//**)", "看本机文件"
        return ("", "") if secret(p) or wide or ("*" in p and tool != "Read") else ("Read(//**)", "看本机文件")
    if tool in ("Edit", "Write", "NotebookEdit"):
        p = os.path.realpath(os.path.join(spec["work"], os.path.expanduser(str(inp.get("file_path") or inp.get("notebook_path") or ""))))
        parts = p.casefold().split(os.sep)
        return ("", "") if secret(p) or ".git" in parts or ".mcp.json" in parts else (
            f"Edit(/{os.path.dirname(p)}/*)", "改 " + os.path.dirname(p) + " 里的文件")
    if tool == "Bash":
        return _bash(spec, inp)
    if tool == "WebFetch":
        h = host(str(inp.get("url") or ""))
        return (f"WebFetch(domain:{h})", f"打开 {h}") if h else ("", "")
    if tool == "WebSearch":
        return "WebSearch", "上网搜索"
    if tool.startswith(CHROME):
        h = host(str(inp.get("url") or "")) if tool[len(CHROME):] == "navigate" and inp.get("url") not in ("back", "forward") else tab_host
        return (f"Browser(site:{h})", f"在 {h} 操作浏览器") if h and tool[len(CHROME):] in CHROME_DO else ("", "")
    if tool.startswith(PW):
        n = tool[len(PW):]
        opens = n == "browser_navigate" or (n == "browser_tabs" and inp.get("action") == "new")
        h = host(str(inp.get("url") or "")) if opens else tab_host
        return (f"Browser(site:{h})", f"在 {h} 操作浏览器") if h and (opens or n in PW_DO) and not inp.get("filename") else ("", "")
    if tool.startswith("mcp__"):
        _, server, name = (tool.split("__", 2) + ["", ""])[:3]
        return ("", "") if SENDS.search(name) else (tool, f"用 {server} 的 {name}")
    return "", ""


def free(tool, inp):
    """浏览器里只看不动的动作。"""
    if tool.startswith(PW):
        n = tool[len(PW):]
        return not inp.get("filename") and (n in PW_READ or (
            n == "browser_tabs" and (inp.get("action") in ("list", "select") or (inp.get("action") == "new" and not inp.get("url")))))
    if not tool.startswith(CHROME):
        return False
    n = tool[len(CHROME):]
    return n in CHROME_READ or (n == "computer" and inp.get("action") in LOOK)



# ---------- 闸门（原 core/talk_hook.py） ----------
FILE_READ = {"Read": "file_path", "Glob": "path", "Grep": "path"}
FILE_WRITE = {"Edit": "file_path", "Write": "file_path", "NotebookEdit": "notebook_path"}
FREE = {"Skill", "ToolSearch", "Task", "Agent", "TodoWrite"}   # 本身不动东西；子任务里的工具同样过这道闸
BATCH = CHROME + "browser_batch"   # 没跑在自动模式时，一批动作看不清，要一步一步来
ASKABLE = {"Bash", "WebFetch", "WebSearch"} | set(FILE_READ) | set(FILE_WRITE)
PROTECTED = {".git", ".claude", ".codebuddy", ".workbuddy", ".mcp.json"}


def inside(work, path, write=False):
    """path（按软链接解开后）在不在这件事的文件夹里。写的时候 .git、.claude 里面不算。"""
    if not isinstance(path, str) or not path:
        return False
    root = os.path.realpath(work)
    p = os.path.realpath(os.path.join(root, os.path.expanduser(path)))
    if p != root and not p.startswith(root + os.sep):
        return False
    parts = os.path.relpath(p, root).casefold().split(os.sep)
    return not (write and PROTECTED & set(parts))


def _mine(spec, path, base=None):
    """工作台自己的代码和数据（这件事的文件夹除外）：改了就等于改闸门。base：相对路径从哪算起（命令里 cd 过）。"""
    from . import config
    work = os.path.realpath(spec["work"])
    p = os.path.realpath(os.path.join(base or work, os.path.expanduser(path)))
    under = lambda d: p == d or p.startswith(d + os.sep)  # noqa: E731
    dirs = (config.ROOT,) + ((os.path.dirname(spec["db"]),) if spec.get("db") else ())
    return not under(work) and any(under(os.path.realpath(d)) for d in dirs)


def _local(spec, text):
    import re
    return bool(re.search(r"(localhost|127\.[\d.]+|0\.0\.0\.0|::1\]):%d\b" % spec.get("port", 8766), text))


def _cd_paths(work, cmd):
    """命令里像路径的词，各自配上它的相对路径从哪算起：前面 cd 进哪个目录就从那算（实测：cd 到别处再 cat ../x，
    以前按这件事的文件夹算，误判成碰工作台自己）。cd 的去处认不出（变量、cd -、括号里的子 shell）就照旧从文件夹算。"""
    import re
    base, out = os.path.realpath(work), []
    plain = not re.search(r"[$`()]|\bpushd\b|\bpopd\b", re.sub(r"'[^']*'", "", cmd))   # 单引号里的 $ 只是字
    for seg in re.split(r"&&|\|\||[;|\n]", cmd):
        words = [w for w in re.split(r"[\s'\"=<>|;&()`]+", seg) if w]
        if words[:1] == ["cd"]:
            to = words[1] if len(words) > 1 else "~"
            if plain and to != "-":
                base = os.path.realpath(os.path.join(base, os.path.expanduser(to)))
            else:
                plain, base = False, os.path.realpath(work)
        b = base if plain else os.path.realpath(work)
        out += [(w, b) for w in words if "/" in w or w.startswith((".", "~")) or w == "me.db"]
    return out


SELF, KEYS = "要动工作台自己的程序或数据", "要碰密钥、密码或登录配置"


def why(spec, tool, inp):
    """自动模式下仍要本人点的动作，给本人看的一句人话；空 = 不用问。"""
    import re
    full = lambda p: os.path.join(spec["work"], os.path.expanduser(str(p or "")))  # noqa: E731
    if tool == "Bash":
        cmd = str(inp.get("command") or "")
        if re.search(r"-m['\"\s]*core\b", cmd):
            return "要发消息、提交，或用工作台自己的命令"
        based = _cd_paths(spec["work"], cmd)
        if any(secret(w) or secret(full(w)) or secret(os.path.join(b, w)) for w, b in based if "://" not in w):
            return KEYS
        if _local(spec, cmd) or re.search(r"\bcom\.[\w-]+\.me\b", cmd) or (any(_mine(spec, w, b) for w, b in based) and not look(spec["work"], cmd, spec.get("cwd"), cd=False)):
            return SELF
        for seg in re.split(r"[;&|\n]+", cmd):
            a = seg.replace("'", "").replace('"', "").split()
            if "git" in a and "push" in a and any(RISKY.match(x) or x.startswith(("+", ":")) for x in a[a.index("push") + 1:]):
                return "要强行覆盖或删除线上的代码"
        return ""
    if tool in FILE_READ:
        p = str(inp.get(FILE_READ[tool]) or "")
        if tool == "Glob":
            p = os.path.join(os.path.expanduser(p), os.path.expanduser(str(inp.get("pattern") or ""))).split("*")[0]
        f = os.path.realpath(full(p))
        if secret(f) and not action(spec, tool, inp)[0]:
            return KEYS
        home = os.path.realpath(os.path.expanduser("~")) + os.sep
        return "要在你整台电脑里翻内容" if tool == "Grep" and home.startswith(f.rstrip(os.sep) + os.sep) else ""
    if tool in FILE_WRITE:
        p = inp.get(FILE_WRITE[tool])
        if secret(full(p)):
            return KEYS
        if PROTECTED & set(os.path.realpath(full(p)).casefold().split(os.sep)):
            return "要改会自动执行的配置"
        return SELF if _mine(spec, str(p or "")) else ""
    if tool == "WebFetch":
        return SELF if _local(spec, str(inp.get("url") or "")) else ""
    if tool.startswith((CHROME, PW)):
        if tool.endswith(("upload", "upload_image")) or (tool == BATCH and "upload" in json.dumps(inp)):
            return "要往网页上传文件"
        return SELF if _local(spec, json.dumps(inp, ensure_ascii=False)) else ""
    if tool.startswith("mcp__"):
        name = tool.split("__", 2)[-1]
        return "要对外发布或改动内容" if SENDS.search(re.sub(r"(^|_)(send|reply)(?=_|$)", "", name)) else ""
    return ""


def _path(spec, tool, inp):
    key = FILE_READ.get(tool) or FILE_WRITE.get(tool)
    p = str(inp.get(key) or "") if key else ""
    if tool == "Glob":
        p = os.path.join(os.path.expanduser(p or "."), os.path.expanduser(str(inp.get("pattern") or ""))).split("*")[0]
    return os.path.join(spec["work"], os.path.expanduser(p)) if p or tool != "Read" else ""


def _own(spec, tool, inp):
    """这件事自己的文件夹随便读写；记忆文件夹自己读写（锁文件除外，留版本）；技能自带的说明只读。"""
    work, mem, sk = spec["work"], spec.get("memory"), spec.get("skills")
    if tool in FILE_READ:
        pat = str(inp.get("pattern") or "") if tool == "Glob" else ""
        if pat.startswith(("/", "~", "\\")) or os.path.isabs(pat) or os.path.splitdrive(pat)[0] or ".." in re.split(r"[/\\]", pat):
            return False
        p = inp.get(FILE_READ[tool])
        if inside(work, p if p else (work if tool != "Read" else "")):
            return True
        if mem and inside(mem, p):
            return True
        if sk and tool != "Glob" and inside(sk, p):   # 技能目录在 ~/.claude 下，只看里面那段像不像密钥
            rel = os.path.relpath(os.path.realpath(os.path.join(work, os.path.expanduser(str(p)))), os.path.realpath(sk))
            return not SECRET.search(oslib.posix(rel))
        return False
    if tool in FILE_WRITE:
        p = inp.get(FILE_WRITE[tool])
        if inside(work, p, write=True):
            return True
        return bool(mem) and inside(mem, p, write=True) and not str(p or "").rstrip("/").endswith(".memory.lock")
    return False


def decide(spec, tool, inp, tab_host=""):
    """返回 (allow / defer / ask / deny, 给本人看的理由)。spec["rules"] 是 permissions.json，spec["kind"] 是这类事的键。"""
    r = spec.get("rules") or base_rules()
    deny, allow, ask = r.get("deny", []), r.get("allow", []), r.get("ask", [])
    if not isinstance(inp, dict) or not isinstance(tool, str) or tool == PW + "browser_run_code_unsafe":
        return "deny", "这个工具不能用"
    if tool == "Bash" and (inp.get("run_in_background") or inp.get("dangerouslyDisableSandbox")):
        return "deny", "这个工具不能用"
    if tool not in ASKABLE | FREE and not (tool.startswith("mcp__") and tool.split("__")[1] in spec.get("servers", [])):
        return "deny", "这个工具不能用"
    if _path_hit(deny, tool, _path(spec, tool, inp)) or matches(deny, spec, tool, inp, tab_host):
        return "deny", "规则不让碰这个"
    if tool in FREE or free(tool, inp) or _own(spec, tool, inp):
        return "allow", "这件事文件夹里的操作或只读查询"
    if matches(allow, spec, tool, inp, tab_host):
        return "allow", "规则放行"
    w = why(spec, tool, inp)
    if w:   # 硬边界：同类同意过才放行（不能记住的每次都问）
        rule = action(spec, tool, inp, tab_host)[0]
        kind = r.get("kinds", {}).get(spec.get("kind") or "", {})
        return ("allow", "这类事本人同意过") if rule and rule in [x.get("rule") for x in kind.get("allow", [])] else ("ask", w)
    if matches(ask, spec, tool, inp, tab_host):
        return "ask", "规则写着这一步要你点"
    return "defer", ""


def forget_tab(spec):
    """换了标签页就不知道当前是哪个网站了，下一步重新打开网址再认。"""
    import sqlite3
    con = sqlite3.connect(spec["db"], timeout=30)
    try:
        con.execute("delete from meta where k=?", (f"talk-tab:{spec['talk_id']}:w",))
        con.commit()
    finally:
        con.close()




# ---------- 规则文件 ----------
FILE = "permissions.json"
READ_ONLY = ["ls", "pwd", "echo", "true", "date", "which", "basename", "dirname", "cat", "head", "tail", "wc", "file",
             "stat", "du", "diff", "sort", "uniq", "cut", "tr", "grep", "find"]
_lock = threading.Lock()


def home(cfg):
    """每人的 Claude 目录：指令 CLAUDE.md、规则 permissions.json、借住的人的会话记录（CLAUDE_CONFIG_DIR）。"""
    return cfg.home / "claude"


def path(cfg):
    return home(cfg) / FILE


def default_deny():
    h = oslib.posix(os.path.realpath(os.path.expanduser("~")))
    from . import config
    root = oslib.posix(os.path.realpath(config.ROOT))
    out = []
    for p in (f"{h}/.config/me/**", f"{h}/.config/me-mail/**", f"{h}/.codebuddy/**", f"{h}/.workbuddy/**",
              f"{h}/.codebuddy.json", f"{h}/.workbuddy-key-fallback", f"{h}/.ssh/**", f"{h}/.aws/**", f"{h}/.gnupg/**",
              f"{root}/users/*/data/*.db", f"{root}/users/*/data/*.db-wal", f"{root}/users/*/data/*.db-shm"):
        out += [f"Read(/{p})", f"Edit(/{p})"]
    return out


def base_rules():
    """没配置时的底线：只读命令放行。"""
    return {"allow": [f"Bash({c}:*)" for c in READ_ONLY] + [f"Bash(git {c}:*)" for c in GIT], "ask": [], "deny": [], "kinds": {}}


def defaults(cfg):
    from . import toolspec
    extra = [p for p, r in toolspec.parse_tools(list(cfg.extra.get("talk", {}).get("auto", []))) if r == toolspec.RISKS["read"]]
    d = base_rules()
    return {**d, "allow": d["allow"] + extra, "deny": default_deny()}


def load(cfg):
    """读规则；没有就按默认建一份（顺带把旧的授权表、技能里的放权等级搬过来）。"""
    p = path(cfg)
    with _lock:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                for k in ("allow", "ask", "deny"):
                    d[k] = [x for x in d.get(k) or [] if isinstance(x, str)]
                d["kinds"] = d.get("kinds") if isinstance(d.get("kinds"), dict) else {}
                d["deny"] += [x for x in default_deny() if x not in d["deny"]]   # 底线不靠文件：后加的密钥位置老用户也生效，删不掉
                return d
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            return defaults(cfg)   # 文件写坏了：按默认办，不覆盖，等人看
        d = defaults(cfg)
        _migrate(cfg, d)
        _write(p, d)
        return d


def _write(p, d):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _update(cfg, fn):
    d = load(cfg)
    with _lock:
        fn(d)
        _write(path(cfg), d)
    return d


OLD_KEY = {"read": ("Read(//**)", "看本机文件"), "search": ("WebSearch", "上网搜索")}


def _old_rule(act):
    """旧授权表的键 → 规则。认不出（cmd: 只存了指纹）的返回空。"""
    if act in OLD_KEY:
        return OLD_KEY[act][0]
    kind, _, v = act.partition(":")
    return {"bash": f"Bash({v}:*)", "web": f"WebFetch(domain:{v})", "site": f"Browser(site:{v})",
            "write": f"Edit(/{v}/*)"}.get(kind) or (act if act.startswith("mcp__") else "")


def _migrate(cfg, d):
    import sqlite3
    try:
        con = sqlite3.connect(cfg.db_path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute("select kind, kind_label, act, label, at from grants").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        rows = []
    for r in rows:
        rule = _old_rule(r["act"] or "")
        if rule:
            k = d["kinds"].setdefault(r["kind"], {"label": r["kind_label"] or r["kind"], "allow": []})
            if rule not in [x["rule"] for x in k["allow"]]:
                k["allow"].append({"rule": rule, "label": r["label"] or rule, "at": r["at"] or 0})
    for f in sorted(cfg.cards_dir.glob("*.md")) if cfg.cards_dir.is_dir() else []:   # 技能里写的放权等级
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        m = re.match(r"\A---\n(.*?)\n---", text, re.S)
        if m and re.search(r"^level:\s*[12]\s*$", m.group(1), re.M):
            n = re.search(r"^name:\s*(\S+)", m.group(1), re.M)
            if n and f"Start({n.group(1)})" not in d["allow"]:
                d["allow"].append(f"Start({n.group(1)})")
        if m and re.search(r"^level\s*:", m.group(1), re.M):
            from . import cards as cards_mod
            try:
                cards_mod.strip_level(f)
            except (OSError, ValueError):
                pass


def framework(cfg):
    """交给框架的那部分（每次 run 的 settings）：只交 deny，放行由闸门判断。"""
    return {"deny": load(cfg)["deny"]}


# ---------- 放权（原来技能的等级） ----------
def started(cfg, card):
    return f"Start({card})" in load(cfg)["allow"]


def set_start(cfg, card, on):
    rule = f"Start({card})"

    def fn(d):
        d["allow"] = [x for x in d["allow"] if x != rule] + ([rule] if on else [])
    _update(cfg, fn)


# ---------- 同类同意过（Q49） ----------
def kind_of(item):
    """(类的键, 类的名字)。"""
    if item["card"]:
        return "card:" + item["card"], item["card"]
    if item["hint"]:
        return "hint:" + item["hint"], item["hint"]
    return "item:" + item["id"], item["title"] or "这件事"


def remembered(cfg, kind, rule):
    return bool(rule) and any(x.get("rule") == rule for x in load(cfg)["kinds"].get(kind, {}).get("allow", []))


def remember(cfg, kind, kind_label, rule, label):
    if not rule or not kind:
        return

    def fn(d):
        k = d["kinds"].setdefault(kind, {"label": kind_label or kind, "allow": []})
        if rule not in [x.get("rule") for x in k["allow"]]:
            k["allow"].append({"rule": rule, "label": label or rule, "at": int(time.time())})
    _update(cfg, fn)


def gid(kind, rule):
    return hashlib.sha1(f"{kind}\0{rule}".encode()).hexdigest()[:12]


def all_json(cfg):
    """「授权」弹框：同类同意过的，按类排。"""
    out = []
    for kind, k in sorted(load(cfg)["kinds"].items(), key=lambda kv: kv[1].get("label") or kv[0]):
        for x in k.get("allow", []):
            out.append({"id": gid(kind, x["rule"]), "kind": kind, "kind_label": k.get("label") or kind,
                        "act": x["rule"], "label": x.get("label") or x["rule"], "at": x.get("at", 0)})
    return out


def drop(cfg, g):
    hit = []

    def fn(d):
        for kind, k in d["kinds"].items():
            keep = [x for x in k.get("allow", []) if gid(kind, x["rule"]) != g]
            if len(keep) != len(k.get("allow", [])):
                hit.append(kind)
            k["allow"] = keep
        d["kinds"] = {kind: k for kind, k in d["kinds"].items() if k.get("allow")}
    _update(cfg, fn)
    return {"ok": True} if hit else {"ok": False, "error": "找不到这条授权"}


# ---------- 规则匹配 ----------
def _glob(rule_path):
    p = rule_path[1:] if rule_path.startswith("//") else os.path.expanduser(rule_path)
    return p


def _path_hit(rules, tool, p):
    """deny 规则里的 Read(...) / Edit(...) 路径。Read 管 Read、Glob、Grep；Edit 管 Edit、Write、NotebookEdit。"""
    want = "Read" if tool in FILE_READ else "Edit" if tool in FILE_WRITE else ""
    if not want or not p:
        return False
    real, p = oslib.posix(os.path.realpath(p)), oslib.posix(p)
    for r in rules:
        m = re.fullmatch(r"(Read|Edit)\((.+)\)", r)
        if m and m.group(1) == want and (fnmatch.fnmatch(real, _glob(m.group(2))) or fnmatch.fnmatch(p, _glob(m.group(2)))):
            return True
    return False


RO_RULE = re.compile(r"Bash\((\w+)(?: (\w+))?:\*\)")   # Bash(cat:*)、Bash(git log:*)


def _bash_ok(rules, spec, cmd):
    """allow 里的 Bash 规则放不放行这条命令：只读白名单（看路径），或 [talk] auto 那种写死的命令模板。"""
    from . import toolspec
    on = {m.group(1) for r in rules if (m := RO_RULE.fullmatch(r)) and (m.group(1) in READ_ONLY or m.group(2) in GIT)}
    if on and look(spec["work"], cmd, spec.get("cwd"), also=[spec.get("memory"), spec.get("skills")], only=on) == "free":
        return True
    tpl = [(r, toolspec.RISKS["read"]) for r in rules if r.startswith("Bash(") and not RO_RULE.fullmatch(r)]
    try:
        risk, _, _ = toolspec.classify(tpl, "Bash", {"command": cmd}) if tpl else (None, 0, 0)
    except Exception:  # noqa: BLE001
        return False
    return risk == toolspec.RISKS["read"]


def matches(rules, spec, tool, inp, tab_host=""):
    """这次调用命中 rules 里哪一条（allow / ask 用）。"""
    if tool == "Bash":   # 命令只按白名单和命令模板认，不按「同一种动作」认（Bash(git log:*) 不等于放过 git log --output）
        return _bash_ok(rules, spec, str(inp.get("command") or ""))
    rule = action(spec, tool, inp, tab_host)[0]
    return bool(rule and rule in rules) or tool in rules
