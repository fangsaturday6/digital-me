"""urllib 小封装。python.org 版 Python 在 Mac 上不带证书，用系统证书。"""
import json
import os
import ssl
import urllib.request
import uuid

_CA = next((p for p in ("/etc/ssl/cert.pem", "/opt/homebrew/etc/ca-certificates/cert.pem") if os.path.exists(p)), None)
SSL_CTX = ssl.create_default_context(cafile=_CA) if _CA else ssl.create_default_context()


def http_text(method, url, headers, body=None, timeout=30):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        return r.read().decode()


def http_multipart(url, headers, fields, filename, data, timeout=120):
    """POST 一个 multipart 表单：普通字段 + 一个名为 file 的文件。返回响应文字。"""
    boundary = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out += [f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode(), str(v).encode(), b"\r\n"]
    quoted = filename.replace("\\", "_").replace('"', "_")
    out += [f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{quoted}\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n".encode(), data, f"\r\n--{boundary}--\r\n".encode()]
    req = urllib.request.Request(url, data=b"".join(out), method="POST",
                                 headers={**headers, "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        return r.read().decode()


class _AllowRedirect(urllib.request.HTTPRedirectHandler):
    """跳转到白名单外的地址就报错，防止被重定向到任意地址。"""

    def __init__(self, allow):
        self.allow = allow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allow(newurl):
            raise ValueError("重定向到了不允许的地址")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_bytes(url, timeout=30, max_bytes=8_000_000, allow=None):
    """GET 下载二进制内容，超过 max_bytes 就报错（ValueError）。allow(url)：起始地址和每次重定向都要满足。"""
    req = urllib.request.Request(url, headers={"User-Agent": "me-assistant"})
    if allow is None:
        resp = urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX)
    else:
        if not allow(url):
            raise ValueError("地址不允许")
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=SSL_CTX), _AllowRedirect(allow))
        resp = opener.open(req, timeout=timeout)
    with resp as r:
        declared = r.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise ValueError(f"文件太大：{declared} 字节")
        data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("文件太大")
    return data
