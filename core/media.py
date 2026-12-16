"""消息里的图片和文件：只从配置的前缀下载，按文件头判断类型对得上才留下，存在 data/media/。"""
import hashlib
import json
import re
import zipfile
from xml.etree import ElementTree as ET
from pathlib import Path
from urllib.parse import unquote, urlsplit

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


def _xml(z, name):
    info = z.getinfo(name)
    if info.file_size > MAX_PART:
        raise ValueError("部件太大")
    return ET.fromstring(z.read(info))


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _xlsx_text(z):
    strings = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in _xml(z, "xl/sharedStrings.xml"):
            strings.append("".join(t.text or "" for t in si.iter() if _local(t.tag) == "t"))
    rels = {r.get("Id"): r.get("Target") for r in _xml(z, "xl/_rels/workbook.xml.rels")}
    out = []
    for sh in (e for e in _xml(z, "xl/workbook.xml").iter() if _local(e.tag) == "sheet"):
        rid = next((v for k, v in sh.attrib.items() if _local(k) == "id"), "")
        target = (rels.get(rid) or "").lstrip("/")
        path = target if target.startswith("xl/") else "xl/" + target
        if path not in z.namelist():
            continue
        out.append(f"## 工作表：{sh.get('name')}")
        for row in (e for e in _xml(z, path).iter() if _local(e.tag) == "row"):
            vals = {}
            for c in (e for e in row if _local(e.tag) == "c"):
                col = re.match(r"[A-Z]+", c.get("r") or "")
                idx = 0
                for ch in (col[0] if col else ""):
                    idx = idx * 26 + ord(ch) - 64
                idx = idx - 1 if col else len(vals)
                t = c.get("t")
                if t == "inlineStr":
                    v = "".join(x.text or "" for x in c.iter() if _local(x.tag) == "t")
                else:
                    v = next((x.text or "" for x in c if _local(x.tag) == "v"), "")
                    if t == "s" and v.isdigit() and int(v) < len(strings):
                        v = strings[int(v)]
                    elif t == "b":
                        v = "是" if v == "1" else "否"
                vals[idx] = v.replace("\t", " ").replace("\n", " ")
            if any(vals.values()):
                out.append("\t".join(vals.get(i, "") for i in range(max(vals) + 1)))
    return "\n".join(out)


def _docx_text(z):
    return "\n".join("".join(t.text or "" for t in p.iter() if _local(t.tag) == "t")
                     for p in _xml(z, "word/document.xml").iter() if _local(p.tag) == "p")


def to_text(path):
    """Excel（xlsx）、Word（docx）转成纯文字，读不了返回 None。PDF、老格式不转：模型自己读，或说读不了。"""
    ext = path.suffix.lower().lstrip(".")
    try:
        with zipfile.ZipFile(path) as z:
            text = _xlsx_text(z) if ext in ("xlsx", "xlsm") else _docx_text(z) if ext == "docx" else None
    except Exception:  # noqa: BLE001
        return None
    if text is None:
        return None
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n……（太长，后面截掉了）"
