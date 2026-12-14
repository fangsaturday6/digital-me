"""消息里的图片：只从配置的前缀下载，按文件头判断真是图片才留下，存在 data/media/。"""
import hashlib
import json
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
