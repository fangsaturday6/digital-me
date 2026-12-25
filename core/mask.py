"""送给模型、显示到页面之前先打码。默认处理密钥和手机号，每人可以在 config.toml 的 [mask].extra 里加规则。"""
import re

SECRET_RE = re.compile(r"(?<![A-Za-z0-9_])(was_ak_|bff-|glpat-|sk-ant-|sk-)[A-Za-z0-9_\-]{8,}")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?(1[3-9]\d)[- ]?\d{4}[- ]?(\d{4})(?!\d)")
# 密码类：关键词后面是分隔符（是/为/:/：/=）就打码；没有分隔符时，紧跟的串要同时有字母和数字才打码，免得误伤"忘记密码了"
PWD_RE = re.compile(r"(?<![A-Za-z])(密码|口令|password|passwd|pwd)([ \t\u3000]*[是为:：=][ \t\u3000是为:：=]*|[ \t\u3000]*)(\S+)", re.I)
# 长附件中的连续字符只从起点尝试匹配邮箱。
EMAIL_TOKEN_RE = re.compile(r"(?<![\w.+-])([\w.+-]+@[\w-]+(?:\.[\w-]+)+[ \t]+)([\x21-\x7e]{8,})")


def _letters_and_digits(s):
    return bool(re.search(r"[A-Za-z]", s)) and bool(re.search(r"\d", s))


def _pwd(m):
    kw, sep, chunk = m.group(1), m.group(2), m.group(3)
    a = re.match(r"[\x21-\x7e]{4,}", chunk)    # 只吃紧跟的 ASCII 串，后面的中文不动
    if not a:
        return m.group(0)
    run = a.group(0)
    if re.search(r"[是为:：=]", sep):
        hit = True
    else:  # 没有分隔符：6 位以上纯数字、字母加数字、含特殊字符才算密码
        hit = ((run.isdigit() and len(run) >= 6) or _letters_and_digits(run)
               or bool(re.search(r"[^A-Za-z0-9]", run)))
    return kw + sep + "••••••" + chunk[len(run):] if hit else m.group(0)


def _email_token(m):
    return m.group(1) + "••••••" if _letters_and_digits(m.group(2)) else m.group(0)


def mask(text, extra=()):
    t = SECRET_RE.sub(lambda m: m.group(1) + "••••••", text or "")
    t = PHONE_RE.sub(r"\1****\2", t)
    t = PWD_RE.sub(_pwd, t)
    t = EMAIL_TOKEN_RE.sub(_email_token, t)
    for pat in extra:
        t = re.sub(pat, "••••", t)
    return t
