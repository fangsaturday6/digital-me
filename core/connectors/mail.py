"""邮件：企业邮箱使用 IMAP/SMTP，Outlook 使用 Graph。同一账号的一串来往算一个会话。

messages 里几个字段的用法：sender_no = 发件人地址；room_id = 这封和它上游的 Message-ID（空格隔开，最后一个是自己），回信接串用；
addrs = 收件人、抄送（JSON），办理时连同信的编号给模型看，回哪封、发给谁、抄送谁、带不带原信由模型定（write）。
"""
import email
import email.policy
import hashlib
import imaplib
import json
import mimetypes
import re
import smtplib
import sys
import time
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid, parseaddr
from html.parser import HTMLParser

from .. import mail_files, mail_settings, store
from .base import RISK_EXTERNAL, Connector

FIRST_WINDOW = 3 * 86400      # 第一次拉最近 3 天；再早的永远不进来
BATCH = 100                   # 一个文件夹一轮最多这么多封，剩下的下一轮接着
MAX_BYTES = 30_000_000        # 含约 20 MB 文件的 MIME 编码开销；多取一字节判断是否截断
BATCH_BYTES = 36_000_000      # 每个文件夹达到预算就停，下轮从已取到的 UID 接着读
MAX_BODY = 6000
MAX_QUOTE = 4000              # 回信里引用的往来最多留这么多，给模型看上下文
AUTH_WAIT = 1800              # 登录被拒后歇半小时再试，免得邮箱被锁；配置一改就立刻重试
TIMEOUT = 20

MSGID_RE = re.compile(r"<[^\s<>]+>")
ROBOT_RE = re.compile(r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounces?)([+._-]|@)", re.I)
REPLY_RE = re.compile(r"^\s*(re|aw|sv|回复|答复|回覆|回復)\s*[:：]", re.I)
SUBJECT_WINDOW = 30 * 86400   # 回信没带编号时，按主题往回找这么久
FORWARD_RE = re.compile(r"^\s*(fwd?|转发|轉寄)\s*[:：]", re.I)
QUOTE_HEAD_RE = re.compile(
    r"^(\s*-{2,}\s*[^-]{0,12}(邮件|郵件|message)[^-]{0,8}-{2,}.*"
    r"|.{0,80}(在|于)\s*\d{1,4}[-/年.].{0,120}(写道|寫道)\s*[:：]\s*"
    r"|\s*On .{0,160} wrote:\s*"
    r"|\s*(发件人|From)\s*[:：].*)$", re.I)


class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "tr", "li", "table", "blockquote", "h1", "h2", "h3", "h4", "hr"}

    def __init__(self):
        super().__init__()
        self.out, self.skip, self.href = [], 0, ""

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "title"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag == "td":
            self.out.append(" ")
        elif tag == "a":
            self.href = dict(attrs).get("href") or ""

    def handle_endtag(self, tag):
        if tag in ("style", "script", "title"):
            self.skip = max(0, self.skip - 1)
        elif tag in ("p", "div", "tr"):
            self.out.append("\n")
        elif tag == "a":
            if self.href.startswith(("http://", "https://")) and self.href not in "".join(self.out[-3:]):
                self.out.append(f" ( {self.href} ) ")
            self.href = ""

    def handle_data(self, data):
        if not self.skip:
            self.out.append(re.sub(r"\s+", " ", data))


def html_text(html):
    p = _Text()
    p.feed(html)
    p.close()
    return "".join(p.out)


def split_quote(text, subject=""):
    """(这一封自己写的, 回信里带的历史邮件)。转发的不拆（转来的内容就是正文）。"""
    if FORWARD_RE.match(subject):
        return text, ""
    lines, cut = text.split("\n"), None
    for i, line in enumerate(lines):
        if QUOTE_HEAD_RE.match(line):
            head = re.match(r"\s*(发件人|From)\s*[:：]", line, re.I)
            # 光一行"发件人："可能是正文，后面几行还有发送时间或收件人才算历史邮件的头
            if head and not re.search(r"(?m)^\s*(发送时间|发送日期|日期|收件人|Sent|Date|To)\s*[:：]", "\n".join(lines[i + 1:i + 6])):
                continue
            cut = i
            break
    mine = lines if cut is None else lines[:cut]
    kept = "\n".join(x for x in mine if not x.startswith(">")).strip()
    if not kept:   # 整封都像引用：宁可全留
        return text, ""
    quoted = [x for x in mine if x.startswith(">")] + ([] if cut is None else lines[cut:])
    return kept, "\n".join(quoted).strip()


def own_words(text, subject=""):
    """去掉回信里带的历史邮件，只留这一封自己写的。"""
    return split_quote(text, subject)[0]


def _part_text(part):
    try:
        return part.get_content()
    except (LookupError, ValueError, KeyError):   # 写错的字符集
        return (part.get_payload(decode=True) or b"").decode("gb18030", "replace")


def body_text(msg):
    part = msg.get_body(preferencelist=("plain", "html"))
    text = ""
    if part is not None:
        text = _part_text(part)
        if part.get_content_type() == "text/html":
            text = html_text(text)
    if not text.strip() and part is not None and part.get_content_type() == "text/plain":
        h = msg.get_body(preferencelist=("html",))
        text = html_text(_part_text(h)) if h is not None else ""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+\n", "\n", text)).strip()


def _head(msg, name):
    try:
        return " ".join(str(msg.get(name) or "").split())
    except Exception:  # noqa: BLE001  写坏的邮件头
        return ""


def _addrs(msg, name):
    """[(姓名, 小写地址)]。"""
    return [(" ".join(n.split())[:40], a.strip().lower()) for n, a in getaddresses([_head(msg, name)]) if "@" in a]


def _ids(msg):
    """(上游 Message-ID 列表, 自己的 Message-ID)。"""
    own = MSGID_RE.findall(_head(msg, "Message-ID"))
    up = MSGID_RE.findall(_head(msg, "References"))
    for x in MSGID_RE.findall(_head(msg, "In-Reply-To"))[:1]:
        if x not in up:
            up.append(x)
    return up, own[0] if own else ""


def _show(x):
    """(姓名, 地址) → 「姓名 <地址>」，给人和模型看，不做信头编码。"""
    n, a = x
    n = re.sub(r'[<>"\\]', "", n)
    return f"{n} <{a}>" if n and n != a else a


def outlook_prefix(address):
    return "o:" + hashlib.sha256(address.strip().lower().encode()).hexdigest()[:16] + ":"


def mailbox_prefix(conv):
    """账号范围从会话编号取，旧邮件仍沿用原来的 m: 和原来的消息键。"""
    return conv.rpartition(":")[0] + ":" if (conv or "").startswith("o:") else "m:"


def browser_reply(conv, state):
    """网页摘要一直由本人在网页回复，切换授权方式也不能把它当成 Graph 邮件。"""
    return (conv or "").startswith("o:") and (conv.rpartition(":")[2].startswith("web-")
                                              or state.get("mode") == "browser")


def key_of(msgid, prefix="m:"):
    scope = "" if prefix == "m:" else prefix
    return hashlib.sha1(f"mail|{scope}{msgid}".encode()).hexdigest()


def _place(conv, to=""):
    source = "Outlook" if (conv or "").startswith("o:") else "邮件"
    return f"{source} · {to}" if to else source


def is_robot(msg, skip_from=()):
    """系统通知、群发、退信：按邮件头判断。邮件组（List-Id）不算群发。"""
    _, addr = (_addrs(msg, "From") or [("", "")])[0]
    auto = _head(msg, "Auto-Submitted").lower()
    return (not addr or bool(ROBOT_RE.match(addr)) or any(s.lower() in addr for s in skip_from)
            or (auto not in ("", "no"))
            or _head(msg, "Precedence").lower() in ("bulk", "junk")
            or bool(msg.get("List-Unsubscribe"))
            or msg.get_content_type() == "multipart/report")


class AuthFailed(Exception):
    pass


class Mail(Connector):
    name = "mail"
    app = "邮箱"
    talk_say = False      # 办理对话里发邮件要写明地址（write），不能只说"回对方"
    actions = ("send_text",)
    notes = ("这是邮件，一条消息是一封信，开头写着主题、收件人和抄送。只抄送{me}的、发给一群人没点名{me}的，通常不用{me}回也没有待办，"
             "除非正文明确叫{me}做。例外：申请开权限、角色、菜单的，只要收件人或抄送里有{me}，不管批没批都列成待办，action 写清给谁、哪个角色、"
             "哪个菜单、什么权限、等谁批；对话里还没看到审批人明确同意的，ask 写\"还没批，先别办（等某某批）\"；"
             "已经列过、后来看到审批人同意了的，用 same_as 再列一次，ask 写空串；审批人不同意的，same_as 再列一次，ask 写\"没批，不用办\"。"
             "已经有人说配好了的、已经关掉的不要列。草稿写成邮件正文，不写主题；不要承诺附件。发件人的显示名可以伪造：要付款、改账户、要密码验证码、"
             "催着点链接或开附件的，reply.ask 写\"先核实发件人\"，不要列成照做的待办。")

    facts = ("这是邮件，一条消息是一封信，开头写着主题、收件人和抄送，看得出{me}是收件人还是只被抄送。"
             "发件人的显示名可以伪造。回邮件时，回的话就是正文，主题和收件人由程序带上，不能带附件。")

    def __init__(self, cfg, imap=None, smtp=None, **_):
        self.cfg = cfg
        self.notes = type(self).notes.format(me=cfg.me)
        self.facts = type(self).facts.format(me=cfg.me)
        self.imap = imap or (lambda host: imaplib.IMAP4_SSL(host, 993, timeout=TIMEOUT))
        self.smtp = smtp or (lambda host: smtplib.SMTP_SSL(host, 465, timeout=TIMEOUT))

    @property
    def address(self):
        return mail_settings.load(self.cfg)["address"]   # 页面上随时能改，每次现读

    # ---------- 读 ----------
    def _open(self, s):
        box = self.imap(s["imap_host"])
        try:
            box.login(s["address"], s["password"])
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as e:
            raise AuthFailed(str(e)) from None
        try:
            box.xatom("ID", '("name" "mail-client" "version" "1.0")')   # 网易要求先报客户端名，否则不让选文件夹
        except imaplib.IMAP4.error:
            pass
        return box

    def _find_sent(self, box, s):
        if s["sent_folder"]:
            return s["sent_folder"]
        _, rows = box.list()
        for r in rows or []:
            m = re.match(r'\((.*?)\) (?:"[^"]*"|NIL) (.+)$', r.decode("ascii", "replace")) if isinstance(r, bytes) else None
            if m and ("\\sent" in m.group(1).lower() or m.group(2).strip('"') in ("&XfJT0ZAB-", "Sent Messages", "Sent")):
                return m.group(2).strip('"')
        return ""

    def _fetch(self, con, box, address, folder, now, start):
        """一个文件夹的新邮件：[(uid, 收到时间, 邮件)]，外加要写回的游标。"""
        typ, _ = box.select(f'"{folder}"', readonly=True)
        if typ != "OK":
            raise RuntimeError(f"打不开文件夹 {folder}")
        valid = (box.response("UIDVALIDITY")[1] or [b""])[0]
        valid = valid.decode() if isinstance(valid, bytes) else str(valid or "")
        ck = f"mail:cursor:{address}:{folder}"
        old_valid, _, uid = (store.meta_get(con, ck, "") or "").partition("|")
        last = int(uid) if old_valid == valid and uid.isdigit() else 0
        if last:
            typ, data = box.uid("SEARCH", None, f"UID {last + 1}:*")
        else:   # 服务器按整天算日期，多看一天，下面再按时间卡
            day = time.gmtime(start - 86400)
            mon = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()[day.tm_mon - 1]
            typ, data = box.uid("SEARCH", None, f"SINCE {day.tm_mday}-{mon}-{day.tm_year}")
        if typ != "OK":
            raise RuntimeError(f"查不了文件夹 {folder}")
        # "n:*" 在没有新邮件时会返回最后一封旧的，要滤掉
        uids = sorted(u for u in (int(x) for x in (data[0] or b"").split()) if u > last)[:BATCH]
        out, size, last_uid = [], 0, None
        for u in uids:
            if size >= BATCH_BYTES:
                break
            last_uid = u
            typ, parts = box.uid("FETCH", str(u), f"(INTERNALDATE BODY.PEEK[]<0.{MAX_BYTES + 1}>)")
            got = next((p for p in parts or [] if isinstance(p, tuple)), None)
            if typ != "OK":
                raise RuntimeError(f"取不了邮件 {u}")
            if got is None:   # 这期间被删了
                continue
            meta = b" ".join(p[0] if isinstance(p, tuple) else p for p in parts if p)
            d = imaplib.Internaldate2tuple(meta)
            at = int(time.mktime(d)) if d else now
            size += len(got[1])
            if at >= start:
                raw = got[1]
                truncated = len(raw) > MAX_BYTES
                msg = email.message_from_bytes(raw[:2_000_000] if truncated else raw, policy=email.policy.default)
                out.append((u, at, msg, truncated))
        return out, (ck, f"{valid}|{last_uid}") if last_uid is not None else None

    def _conv(self, con, up, msgid, subject="", at=0, addrs=(), who=(), prefix="m:"):
        for x in reversed(up):   # 上游哪封已经在库里，就跟它一个会话
            r = con.execute("select conv from messages where key=?", (key_of(x, prefix),)).fetchone()
            if r and r["conv"].startswith(prefix):
                return r["conv"]
        r = self._by_subject(con, subject, at, addrs, who, prefix)
        if r:
            return r
        return prefix + hashlib.sha1((up[0] if up else msgid).encode()).hexdigest()[:16]

    def _by_subject(self, con, subject, at, addrs, who, prefix):
        """回信没带上游编号的（网易企业邮等客户端会这样）：主题是「回复：X」，就找最近一封主题 X、
        往来的人对得上的接上——那封的发件人在这封的收发人里，或这封的发件人在那封的收件人/抄送里。"""
        if not REPLY_RE.match(subject or ""):
            return ""
        want = self._subject("主题：" + subject)
        if not want:
            return ""
        for r in con.execute("select conv, sender_no, content from messages where source=? and conv glob ? "
                             "and conv not glob 'o:*:web-*' and msg_time between ? and ? "
                             "order by msg_time desc, rowid desc limit 500",
                             (self.name, prefix + "*", at - SUBJECT_WINDOW, at)):
            if self._subject(r["content"]) != want:
                continue
            heads = "\n".join(x for x in (r["content"] or "").split("\n")[:3] if x.startswith(("收件人：", "抄送：")))
            if (r["sender_no"] or "") in addrs or any(w and w in heads for w in who):
                return r["conv"]
        return ""

    def to_message(self, con, msg, at, mine, address, *, outlook=False):
        """一封邮件 → 入库的消息。"""
        up, msgid = _ids(msg)
        name, addr = (_addrs(msg, "From") or [("", "")])[0]
        if not msgid:   # 没有编号的：按内容定一个稳定的
            msgid = "<" + hashlib.sha1(f"{addr}|{_head(msg, 'Date')}|{_head(msg, 'Subject')}|{at}".encode()).hexdigest() + "@none>"
        subject = _head(msg, "Subject") or "（没有主题）"
        to, cc = _addrs(msg, "To"), _addrs(msg, "Cc")

        def people(xs):
            return "、".join(self.cfg.me if a == address else n or a for n, a in xs[:8]) + (f"等 {len(xs)} 人" if len(xs) > 8 else "")

        body, quoted = split_quote(body_text(msg), subject)
        if len(body) > MAX_BODY:
            body = body[:MAX_BODY] + "\n（太长，后面省略）"
        files = [mail_files.clean(p.get_filename()) for p in msg.iter_attachments() if p.get_filename()]
        lines = [f"主题：{subject}", f"收件人：{people(to)}" if to else "", f"抄送：{people(cc)}" if cc else "", "", body,
                 *(f"[附件 {f}]" for f in files if f)]
        content = "\n".join(x for i, x in enumerate(lines) if x or i == 3)
        sender = self.cfg.me if mine else (name if name and name != self.cfg.me else addr)   # 显示名冒充本人的，用地址
        other = next(((n or a) for n, a in to if a != address), None)
        prefix = outlook_prefix(address) if outlook else "m:"
        conv = self._conv(con, up, msgid, subject, at, {a for _, a in [(name, addr), *to, *cc]},
                          {x for x in (name, addr) if x and x != self.cfg.me}, prefix)
        return {"key": key_of(msgid, prefix), "source": self.name, "channel": "mail", "conv": conv,
                "room_id": " ".join(up[:1] + up[1:][-9:] + [msgid]), "sender": sender, "sender_no": None if mine else addr,
                "receiver": other if mine else self.cfg.me, "msg_time": at, "msg_type": "text", "content": content,
                "inbound": 0 if mine else 1, "at_me": 1 if not mine and any(a == address for _, a in to) else 0,
                "quoted": quoted[:MAX_QUOTE],
                "addrs": json.dumps({"to": [_show(x) for x in to[:30]], "cc": [_show(x) for x in cc[:30]]}, ensure_ascii=False)}

    def pull(self, con, now, log):
        errors = []
        for name, fetch in (("企业邮箱", self._pull_imap), ("Outlook", self._pull_outlook)):
            try:
                errors.extend(fetch(con, now, log))
            except Exception as e:  # noqa: BLE001  一个账号异常不阻塞另一个，日志不带网络请求内容
                con.rollback()
                log(f"{name}拉取异常：{type(e).__name__}")
                errors.append(f"{name}：同步失败，下一轮再试")
        return errors

    def _pull_outlook(self, con, now, log):
        from .. import outlook_sync
        return outlook_sync.pull(self, con, now, log)

    def _pull_imap(self, con, now, log):
        s = mail_settings.load(self.cfg)   # 这一轮从头到尾用同一份，中途改了配置下一轮生效
        if not s["enabled"]:
            return []
        if not s["address"]:  # 只接了 Outlook 时，企业邮箱可以留空
            from .. import outlook_auth
            if outlook_auth.status(self.cfg).get("connected"):
                return []
        if not s["address"] or not s["password"]:
            return ["没配邮箱"]
        stamp = mail_settings.stamp(self.cfg)
        at, _, old = (store.meta_get(con, "mail:auth_failed", "") or "").partition("|")
        if at.isdigit() and old == stamp and now - int(at) < AUTH_WAIT:
            return ["登录被拒"]
        start = int(store.meta_get(con, "mail:start", 0) or 0)
        if not start:
            start = now - FIRST_WINDOW
            store.meta_set(con, "mail:start", start)
            con.commit()
        try:
            box = self._open(s)
        except AuthFailed as e:
            log(f"邮箱登录被拒：{e}")
            store.meta_set(con, "mail:auth_failed", f"{now}|{stamp}")
            con.commit()
            return ["登录被拒"]
        except (OSError, imaplib.IMAP4.error) as e:
            log(f"邮箱连不上：{e}")
            return ["连不上"]
        errors, got, cursors = [], [], []
        try:
            try:
                sent = self._find_sent(box, s)
                if not sent:
                    errors.append("找不到已发送")
            except (OSError, imaplib.IMAP4.error) as e:
                sent = ""
                errors.append(f"文件夹列表：{e}")
            for folder, mine in (("INBOX", False), (sent, True)):
                if not folder:
                    continue
                try:
                    rows, cur = self._fetch(con, box, s["address"], folder, now, start)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{folder}: {e}")
                    log(f"邮件 {folder}：没拉到（{e}）")
                    continue
                got += [(t, u, mine, m, cut) for u, t, m, cut in rows]
                if cur:
                    cursors.append(cur)
        finally:
            try:
                box.logout()
            except Exception:  # noqa: BLE001
                pass
        # 网络都走完了才写库，不长时间占着写锁
        n = skipped = 0
        for t, u, mine, m, cut in sorted(got, key=lambda x: x[:2]):
            try:
                own = (_addrs(m, "From") or [("", "")])[0][1] == s["address"]
                # 收件箱里发件人是自己的：真的那份在已发送里，别的可能是冒充，都不收
                if not mine and (own or is_robot(m, s["skip_from"])):
                    skipped += 1
                    continue
                row = self.to_message(con, m, t, mine, s["address"])
                files = mail_files.collect(self.cfg, m, truncated=cut)
                n += store.insert_message(con, {**row, "mail_files": json.dumps(files, ensure_ascii=False)})
            except Exception as e:  # noqa: BLE001  一封写坏的不挡后面的
                log(f"有一封邮件读不了，跳过：{type(e).__name__}: {e}")
                skipped += 1
        for k, v in cursors:
            store.meta_set(con, k, v)
        con.commit()
        log(f"邮件：{len(got)} 封，新 {n} 封，跳过通知和群发 {skipped} 封")
        return errors

    def check(self):
        """照现在的配置登一次收信和发信，不读信也不发信。"""
        s = mail_settings.load(self.cfg)
        if not s["address"] or not s["password"]:
            return {"ok": False, "field": "password", "error": "还没填授权码"}
        try:
            box = self._open(s)
        except AuthFailed:
            return {"ok": False, "field": "password", "error": "收信登录被拒，检查授权码，以及邮箱里 IMAP 有没有开"}
        except Exception as e:  # noqa: BLE001
            print(f"收信连不上：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return {"ok": False, "field": "imap_host", "error": "连不上收信服务器"}
        try:
            if box.select('"INBOX"', readonly=True)[0] != "OK":
                return {"ok": False, "field": "imap_host", "error": "登录了，但打不开收件箱"}
        except Exception as e:  # noqa: BLE001
            print(f"收件箱打不开：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return {"ok": False, "field": "imap_host", "error": "登录了，但打不开收件箱"}
        finally:
            try:
                box.logout()
            except Exception:  # noqa: BLE001
                pass
        try:
            out = self.smtp(s["smtp_host"])
        except Exception as e:  # noqa: BLE001
            print(f"发信连不上：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return {"ok": False, "field": "smtp_host", "error": "收信正常，连不上发信服务器"}
        try:
            out.login(s["address"], s["password"])
        except Exception as e:  # noqa: BLE001
            print(f"发信登录失败：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return {"ok": False, "field": "smtp_host", "error": "收信正常，发信登录没通过，看看 SMTP 有没有开"}
        finally:
            try:
                out.quit()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True}

    def explain(self, errors):
        outlook = [e for e in errors if e.startswith("Outlook：")]
        company = self._explain_imap([e for e in errors if not e.startswith("Outlook：")])
        return "；".join(e for e in [company, *outlook] if e)

    @staticmethod
    def _explain_imap(errors):
        if not errors:
            return ""
        if "没配邮箱" in errors:
            return "邮箱还没配好，去「设置」里填"
        if "登录被拒" in errors:
            return "邮箱登录被拒，去「设置」里检查授权码"
        if "连不上" in errors:
            return "连不上邮箱，下一轮再试"
        if errors == ["找不到已发送"]:
            return "没找到邮箱的已发送文件夹，看不到你在别处回的信"
        return "部分邮件没拉到，下一轮补"

    @staticmethod
    def _subject(content):
        m = re.match(r"主题：(.*)", content or "")
        s = m.group(1) if m else ""
        return re.sub(r"^(\s*(re|aw|sv|fwd?|回复|答复|回覆|回復|转发|轉寄)\s*[:：]\s*)+", "", s, flags=re.I).strip()

    def label(self, conv, channel, rows):
        """标题"对方：主题"；位置里写明回信会发到哪个地址。"""
        if not rows:
            return _place(conv), _place(conv)
        last_in = next((r for r in reversed(rows) if r["inbound"]), None)
        who = last_in["sender"] if last_in else rows[-1]["receiver"]
        subject = self._subject(rows[-1]["content"])[:30]
        title = "：".join(x for x in (who, subject) if x) or "邮件"
        return title.replace(" · ", " "), _place(conv, last_in["sender_no"] if last_in else "")

    # ---------- 做 ----------
    def reply_to(self, conv, channel, title):
        return title

    def risk(self, action, item):
        return RISK_EXTERNAL   # 永远等本人点

    def _sender(self, conv):
        if (conv or "").startswith("o:"):
            from .. import outlook_auth
            state = outlook_auth.status(self.cfg)
            if browser_reply(conv, state):
                return {"ok": False, "error": "请在 Outlook 网页核对原信和收件人后发送，me 未发送"}
            address = state.get("address", "")
            if not (address and state.get("enabled") and state.get("connected") and conv.startswith(outlook_prefix(address))):
                return {"ok": False, "error": "原 Outlook 账号未连接或已停用，没发出去"}
            return {"address": address, "outlook": True}
        s = mail_settings.load(self.cfg)
        if not s["enabled"] or not s["address"] or not s["password"]:
            return {"ok": False, "error": "邮箱没配好或者关着，去「设置」里看"}
        return s

    def act(self, action, con, item, text):
        if action != "send_text":
            raise ValueError(f"邮件不支持动作 {action}")
        s = self._sender(item["conv"])
        if "error" in s:
            return s
        row = con.execute("select * from messages where conv=? and source='mail' and inbound=1 and msg_time<=? "
                          "order by msg_time desc, rowid desc limit 1", (item["conv"], item["last_msg_time"] or 0)).fetchone()
        to = row["sender_no"] if row else ""
        if not mail_settings.ADDR_RE.fullmatch(to or "") or item["place"] != _place(item["conv"], to):
            return {"ok": False, "error": "收件人对不上，没发出去，去邮箱里回"}
        return self._deliver(con, s, to, "" if row["sender"] == to else row["sender"], "Re: " + self._subject(row["content"]),
                             MSGID_RE.findall(row["room_id"] or ""), text)

    def write(self, con, item, to, text, cc=(), reply_to="", subject="", quote=True, files=()):
        """办理对话里写信。回哪封（reply_to：资料里的信编号）、抄送谁、带不带原信，都由模型定；不写回哪封就新起一封。"""
        to = to.strip().lower()
        if isinstance(cc, str):
            cc = re.split(r"[,，;；、\s]+", cc)
        cc = [str(x).strip().lower() for x in cc or () if str(x).strip()]
        if not all(mail_settings.ADDR_RE.fullmatch(x) for x in [to, *cc]):
            return {"ok": False, "error": "邮箱地址不对，没发出去"}
        row = None
        if str(reply_to or "").strip():
            row = letter(con, item, reply_to)
            if not row:
                return {"ok": False, "error": f"找不到{reply_to}，回信写资料里那封信前面的编号（信xxxxxx）"}
        else:
            scopes = {mailbox_prefix(c) for c in store.convs_of(con, item["id"]) if c.startswith(("o:", "m:"))}
            if scopes - {mailbox_prefix(item["conv"])}:
                return {"ok": False, "error": "涉及多个发件账号，请指定要回复的信件编号"}
        s = self._sender(row["conv"] if row else item["conv"])
        if "error" in s:
            return s
        cc = list(dict.fromkeys(x for x in cc if x not in (to, s["address"].lower())))
        names = known_names(row)
        if row:
            subject = "Re: " + self._subject(row["content"])
        else:
            subject = " ".join(str(subject or "").split()) or " ".join((item["title"] or "").split())
        if quote and row:
            text = text.rstrip() + "\n\n" + quoted_letter(row, self.cfg.me)
        return self._deliver(con, s, to, names.get(to, ""), subject, MSGID_RE.findall(row["room_id"] or "") if row else [],
                             text, [(names.get(x, ""), x) for x in cc], files)

    def _deliver(self, con, s, to, name, subject, ids, text, cc=(), files=()):
        address = s["address"]
        msgid = make_msgid(domain=address.split("@")[-1])
        try:
            m = EmailMessage()
            m["From"] = formataddr((self.cfg.me, address))
            m["To"] = formataddr((name, to))
            if cc:
                m["Cc"] = ", ".join(formataddr(x) for x in cc)
            m["Subject"] = subject
            m["Date"] = email.utils.formatdate(localtime=True)
            m["Message-ID"] = msgid
            if ids and not ids[-1].endswith("@none>"):
                m["In-Reply-To"] = ids[-1]
                m["References"] = " ".join(ids)
            m.set_content(text)
            for f in files:   # 附件：按扩展名认类型，认不出就当普通文件
                kind = (mimetypes.guess_type(f.name)[0] or "application/octet-stream").split("/", 1)
                m.add_attachment(f.read_bytes(), maintype=kind[0], subtype=kind[1], filename=f.name)
            assert parseaddr(str(m["To"]))[1].lower() == to
            assert [a.lower() for _, a in getaddresses([str(m["Cc"] or "")]) if a] == [a for _, a in cc]
        except Exception as e:  # noqa: BLE001
            print(f"邮件拼不出来：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return {"ok": False, "error": "这封信拼不出来，没发出去，去邮箱里回"}
        outlook = s.get("outlook", False)
        error = self._send_graph(address, m) if outlook else self._send_smtp(s, m, to, cc)
        if error:
            return error
        try:   # 自己这封先记上；以后从已发送里拉到同一封，按编号去重
            sent = email.message_from_bytes(m.as_bytes(), policy=email.policy.default)
            store.insert_message(con, self.to_message(con, sent, int(time.time()), True, address, outlook=outlook), processed=1)
        except Exception as e:  # noqa: BLE001  信已经发出去了
            print(f"发出的邮件没记上：{type(e).__name__}", file=sys.stderr, flush=True)
        return {"ok": True, "ext_id": msgid, "status": "sent", "cc": [a for _, a in cc],
                **({"by": "Outlook"} if outlook else {})}

    def _send_graph(self, address, msg):
        from .. import outlook_auth
        try:
            outlook_auth.send(self.cfg, address, msg.as_bytes(policy=email.policy.SMTP))
        except outlook_auth.OutlookError as e:
            return {"ok": False, "error": str(e), "unknown": e.unknown}
        except Exception as e:  # noqa: BLE001  请求可能已送达，绝不自动重发
            print(f"Outlook 发送中断：{type(e).__name__}", file=sys.stderr, flush=True)
            return {"ok": False, "unknown": True, "error": "发送结果没确认，请去 Outlook 检查已发送"}

    def _send_smtp(self, s, m, to, cc):
        address = s["address"]
        try:
            box = self.smtp(s["smtp_host"])
        except Exception as e:  # noqa: BLE001
            print(f"发信连不上：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return {"ok": False, "retry": True, "error": "连不上发信服务器，没发出去"}
        try:
            try:
                box.login(address, s["password"])
            except Exception as e:  # noqa: BLE001
                print(f"发信登录失败：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
                return {"ok": False, "error": "发信登录没通过，没发出去，检查授权码"}
            try:
                box.send_message(m, from_addr=address, to_addrs=[to, *(a for _, a in cc)])
            except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError,
                    smtplib.SMTPHeloError, smtplib.SMTPNotSupportedError) as e:   # 服务器明确说不收
                print(f"发信被拒：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
                return {"ok": False, "error": "邮箱服务器没收下这封信，没发出去"}
            except Exception as e:  # noqa: BLE001  写请求不重试，结果未知
                print(f"发信中断：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
                return {"ok": False, "unknown": True, "error": "发送结果没确认，先别重发，去邮箱里看一眼"}
        finally:
            try:
                box.quit()
            except Exception:  # noqa: BLE001
                pass

    def track(self, ext_id):
        return "sent"   # 服务器收下就算发出


def letter_code(key):
    """办理资料里一封信的编号，模型回信时用它说回哪封。"""
    return "信" + str(key or "")[:6]


def letter(con, item, code):
    """这件事（连同并进来的、转给它的回复）里编号对得上的那封信；对不上返回 None。"""
    k = str(code or "").strip().removeprefix("信")
    if not re.fullmatch(r"[0-9a-f]{6,40}", k):   # 写了整串消息编号也认
        return None
    k = k[:6]
    convs = store.convs_of(con, item["id"]) or [item["conv"]]
    rows = con.execute(f"select * from messages where source='mail' and substr(key,1,6)=? and conv in ({','.join('?' * len(convs))}) "
                       "order by msg_time desc", (k, *convs)).fetchall()
    return rows[0] if len(rows) == 1 else None


def addrs_of(row):
    try:
        d = json.loads(row["addrs"] or "{}") if row else {}
    except (ValueError, TypeError, IndexError, KeyError):
        d = {}
    return {k: [x for x in d.get(k) or [] if isinstance(x, str)] for k in ("to", "cc")}


def known_names(row):
    """{地址: 姓名}：从这封信里认出来的，写信头时带上姓名。"""
    if not row:
        return {}
    a = addrs_of(row)
    out = {addr.lower(): " ".join(n.split()) for n, addr in getaddresses(a["to"] + a["cc"]) if addr and n}
    if row["sender_no"] and row["sender"] and row["sender"] != row["sender_no"]:
        out[row["sender_no"].lower()] = row["sender"]
    return out


def quoted_letter(row, me):
    """附在回信下面的原信，样子和邮箱里点「回复」带的一样。"""
    lines = (row["content"] or "").split("\n")
    subject = re.match(r"主题：(.*)", lines[0])
    while lines and re.match(r"(主题|收件人|抄送)：", lines[0]):   # 开头几行是入库时拼的信头
        lines.pop(0)
    body = "\n".join(lines).strip()
    a = addrs_of(row)
    frm = me if not row["inbound"] else _show((row["sender"] or "", row["sender_no"])) if row["sender_no"] else row["sender"]
    head = ["------------------ 原始邮件 ------------------", f"发件人：{frm}",
            f"发送时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime(row['msg_time']))}"]
    head += [f"收件人：{'，'.join(a['to'])}"] if a["to"] else []
    head += [f"抄送：{'，'.join(a['cc'])}"] if a["cc"] else []
    head.append(f"主题：{subject.group(1) if subject else ''}")
    old = (row["quoted"] or "").strip()
    return "\n".join(head) + "\n\n" + body + (f"\n\n{old}" if old else "")
