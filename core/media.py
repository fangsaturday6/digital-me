"""消息里的图片和文件：只从配置的前缀下载，按文件头判断类型对得上才留下，存在 data/media/。"""
import hashlib
import io
import json
import re
import shutil
import subprocess
import threading
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

from .http import http_bytes

EXTS = ("png", "jpg", "gif", "webp")


def sniff(data):
    """按文件头魔数判断图片类型，不是 PNG/JPEG/GIF/WEBP 返回 None。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def media_dir(cfg):
    return Path(cfg.data_dir) / "media"


def stem(url):
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def media_url(content):
    """消息内容里取出地址：直接是地址，或 JSON 里的第一个 http 字符串。"""
    c = (content or "").strip()
    if c.startswith("{"):
        try:
            obj = json.loads(c)
        except ValueError:
            return None
        c = next((v for v in (obj.values() if isinstance(obj, dict) else ())
                  if isinstance(v, str) and v.startswith("http")), "")
    return c if c.startswith("http") else None


def file_name(content):
    c = (content or "").strip()
    path = urlsplit(c).path if c.startswith("http") else c
    return unquote(path.rsplit("/", 1)[-1]) or "文件"


def allowed(cfg, url):
    prefix = (cfg.wecom or {}).get("media_prefix") or ""
    return (isinstance(url, str) and prefix.startswith("https://") and url.startswith(prefix)
            and url.isascii() and not any(c.isspace() for c in url))


def local_name(cfg, url):
    """已经下载到本地的文件名；没有就返回 None。不下载。"""
    if not allowed(cfg, url):
        return None
    return next((f"{stem(url)}.{e}" for e in EXTS if (media_dir(cfg) / f"{stem(url)}.{e}").exists()), None)


def fetch_image(cfg, url, http=None):
    """下载图片，返回本地路径；地址不在白名单、不是图片、下载失败都返回 None，不抛异常。"""
    if not allowed(cfg, url):
        return None
    have = local_name(cfg, url)
    if have:
        return media_dir(cfg) / have
    try:
        data = http(url) if http else http_bytes(url, allow=lambda u: allowed(cfg, u))
        ext = sniff(data) if isinstance(data, bytes) else None
        if not ext:
            return None
        d = media_dir(cfg)
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{stem(url)}.{ext}"
        tmp = d / f".{p.name}.tmp"
        tmp.write_bytes(data)
        tmp.replace(p)
        return p
    except Exception:  # noqa: BLE001
        return None


# ---------- 来信文件（Excel、Word、PDF 这类）：办理时放进这件事的文件夹，模型在自己文件夹里读，不用满电脑找 ----------
ZIP, OLE = b"PK\x03\x04", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
FILE_MAGIC = {"xlsx": ZIP, "xlsm": ZIP, "docx": ZIP, "pptx": ZIP, "xls": OLE, "doc": OLE, "ppt": OLE,
              "pdf": b"%PDF", "csv": b"", "txt": b""}   # 空的：纯文本，只要求不含 NUL
MAX_FILE_BYTES = 20_000_000
MAX_TEXT = 200_000      # 转出来的文字版最多这么多字
MAX_PART = 50_000_000   # 压缩包里单个部件解开后的上限，防压缩炸弹


def file_ext(url):
    m = re.search(r"\.([A-Za-z0-9]{2,5})$", file_name(url))
    return m[1].lower() if m else ""


def local_file(cfg, url):
    """已经下载到本地的来信文件路径；没有就返回 None。不下载。"""
    ext = file_ext(url or "")
    if ext not in FILE_MAGIC or not allowed(cfg, url):
        return None
    p = media_dir(cfg) / f"{stem(url)}.{ext}"
    return p if p.exists() else None


def fetch_file(cfg, url, http=None):
    """下载来信文件，返回本地路径。地址不在白名单、类型不收、文件头和扩展名对不上、下载失败都返回 None，不抛异常。"""
    ext = file_ext(url or "")
    if ext not in FILE_MAGIC or not allowed(cfg, url):
        return None
    have = local_file(cfg, url)
    if have:
        return have
    try:
        data = http(url) if http else http_bytes(url, max_bytes=MAX_FILE_BYTES, allow=lambda u: allowed(cfg, u))
        magic = FILE_MAGIC[ext]
        if not isinstance(data, bytes) or not data or not data.startswith(magic) or (not magic and b"\x00" in data[:4096]):
            return None
        d = media_dir(cfg)
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{stem(url)}.{ext}"
        tmp = d / f".{p.name}.tmp"
        tmp.write_bytes(data)
        tmp.replace(p)
        return p
    except Exception:  # noqa: BLE001
        return None


MAX_XML_TOTAL = 100_000_000
MAX_COLUMNS = 16_384  # Excel 的最后一列为 XFD
PDF_TIMEOUT = 8
TRUNCATED = "\n……（太长，后面截掉了）"


def _xml(z, name):
    info = z.getinfo(name)
    if info.file_size > MAX_PART:
        raise ValueError("部件太大")
    raw = z.read(info)
    if b"<!DOCTYPE" in raw.replace(b"\0", b""):
        raise ValueError("不处理带 DTD 的附件")
    return raw


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _records(z, name, tag):
    """逐行读，取够文字就能停，避免大表整张展开。"""
    parents, record, nodes = [], None, 0
    for event, element in ET.iterparse(io.BytesIO(_xml(z, name)), events=("start", "end")):
        if event == "start":
            parents.append(element)
            nodes += 1
            if len(parents) > 128 or nodes > 200_000:
                raise ValueError("XML 层次过深或单条记录过大")
            if record is None and _local(element.tag) == tag:
                record = element
            continue
        parents.pop()
        if element is record:
            yield element
            record = None
        if record is None and parents:
            parents[-1].remove(element)
            nodes = 0


def _plain(node):
    return "".join(t.text or "" for t in node.iter() if _local(t.tag) == "t")


def _row_text(row, strings):
    vals = {}
    for c in (e for e in row if _local(e.tag) == "c"):
        col = re.match(r"[A-Z]+", c.get("r") or "")
        idx = 0
        for ch in (col[0] if col else ""):
            idx = idx * 26 + ord(ch) - 64
            if idx > MAX_COLUMNS:
                raise ValueError("列号越界")
        idx = idx - 1 if col else len(vals)
        if idx >= MAX_COLUMNS:
            raise ValueError("列号越界")
        t = c.get("t")
        v = next((x.text or "" for x in c if _local(x.tag) == "v"), "")
        if t == "inlineStr":
            v = _plain(c)
        elif t == "s" and v.isdigit() and int(v) < len(strings):
            v = strings[int(v)]
        elif t == "b":
            v = "是" if v == "1" else "否"
        vals[idx] = v
    if not any(vals.values()):
        return ""
    # 共享字符串可能被整行重复引用，拼接前就限长。
    out = io.StringIO()
    for i in range(max(vals) + 1):
        if i:
            out.write("\t")
        out.write(vals.get(i, "")[:MAX_TEXT + 1].replace("\t", " ").replace("\n", " "))
        if out.tell() > MAX_TEXT:
            break
    return out.getvalue()


def _xlsx_lines(z):
    names = set(z.namelist())
    strings = [_plain(si) for si in _records(z, "xl/sharedStrings.xml", "si")] if "xl/sharedStrings.xml" in names else []
    rels = {r.get("Id"): r.get("Target") for r in _records(z, "xl/_rels/workbook.xml.rels", "Relationship")}
    seen = set()
    for sh in _records(z, "xl/workbook.xml", "sheet"):
        rid = next((v for k, v in sh.attrib.items() if _local(k) == "id"), "")
        target = (rels.get(rid) or "").lstrip("/")
        path = target if target.startswith("xl/") else "xl/" + target
        if not path.startswith("xl/worksheets/") or not path.endswith(".xml") or path not in names or path in seen:
            continue
        seen.add(path)
        yield f"## 工作表：{sh.get('name')}"
        for row in _records(z, path, "row"):
            if text := _row_text(row, strings):
                yield text


def _office_lines(z, ext):
    parts = z.infolist()
    if len(parts) > 10_000 or sum(i.file_size for i in parts if i.filename.endswith((".xml", ".rels"))) > MAX_XML_TOTAL:
        raise ValueError("压缩包过大")
    if ext in ("xlsx", "xlsm"):
        yield from _xlsx_lines(z)
    elif ext == "docx":
        yield from (_plain(p) for p in _records(z, "word/document.xml", "p"))
    elif ext == "pptx":
        slides = [(int(m[1]), name) for name in z.namelist() if (m := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name))]
        for number, name in sorted(set(slides)):
            yield f"## 幻灯片 {number}"
            yield from (_plain(p) for p in _records(z, name, "p"))


def _pdf_text(path):
    tool = shutil.which("pdftotext") or shutil.which("pdftotext", path="/opt/homebrew/bin:/usr/local/bin")
    if not tool:
        return None
    args = [tool, "-enc", "UTF-8", str(path.resolve()), "-"]
    # 不持久化原始提取结果，限制读取量；超时直接结束转换进程。
    limit = 4 * (MAX_TEXT + 1)
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        timer = threading.Timer(PDF_TIMEOUT, proc.kill)
        timer.start()
        try:
            raw = proc.stdout.read(limit)
            if len(raw) == limit:
                proc.kill()
            elif proc.wait() != 0:
                return None
        finally:
            timer.cancel()
    text = raw.decode("utf-8", "replace")
    return text[:MAX_TEXT] + TRUNCATED if len(text) > MAX_TEXT else text.strip() or None


def to_text(path):
    """提取 Office 和文字 PDF，不运行宏。无文字、格式异常或缺少转换工具时返回 None。"""
    ext = path.suffix.lower().lstrip(".")
    try:
        if ext not in ("pdf", "docx", "xlsx", "xlsm", "pptx") or path.stat().st_size > MAX_FILE_BYTES:
            return None
        if ext == "pdf":
            return _pdf_text(path)
        out = io.StringIO()
        with zipfile.ZipFile(path) as z:
            for i, line in enumerate(_office_lines(z, ext)):
                if i:
                    out.write("\n")
                out.write(line[:MAX_TEXT + 1])
                if out.tell() > MAX_TEXT:
                    return out.getvalue()[:MAX_TEXT] + TRUNCATED
        return out.getvalue() or None
    except Exception:  # noqa: BLE001  不可信的收件格式出错时仍保留原件
        return None
