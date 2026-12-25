"""个人 Outlook 的本机 OAuth 登录。只把刷新令牌存到每人独立的私有文件，访问令牌留在内存。"""
import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from . import config, mail_settings, oslib, outlook_chrome
from .http import SSL_CTX

LOGIN = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = "offline_access User.Read Mail.Read Mail.Send"
CALLBACK = "/outlook/callback"
MAX_BYTES = 16 * 1024 * 1024
CLIENT = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
EXPIRED = "登录请求已失效，请回到 me 重新登录"
_lock = threading.RLock()
_pending, _errors, _cache = {}, {}, {}


class OutlookError(Exception):
    def __init__(self, message, *, unknown=False):
        super().__init__(message)
        self.unknown = unknown


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_open = build_opener(HTTPSHandler(context=SSL_CTX), _NoRedirect()).open


def _request(url, data=None, token="", *, sending=False):
    """禁止重定向，错误中不包含 URL、微软返回的正文或令牌。发信超时不能重试。"""
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
        headers["Prefer"] = 'outlook.body-content-type="text"'
    if sending:
        headers["Content-Type"] = "text/plain"
    elif data is not None:
        data = urlencode(data).encode()
    try:
        with _open(Request(url, data=data, headers=headers), timeout=20) as response:
            if sending:
                if response.status != 202:
                    raise OutlookError("发送结果未确认，请查看 Outlook 已发送", unknown=True)
                return {}
            body = response.read(MAX_BYTES + 1)
            if len(body) <= MAX_BYTES and isinstance(result := json.loads(body), dict):
                return result
            raise OutlookError("微软返回的数据无法读取")
    except HTTPError as e:
        if e.code in (401, 403) or (url == LOGIN + "/token" and e.code == 400):
            raise OutlookError("微软授权未通过或已过期，请在「账号」重新登录 Outlook") from None
        if e.code == 429:
            raise OutlookError("微软请求过于频繁，请稍后再试") from None
        if sending and e.code >= 500:
            raise OutlookError("发送结果未确认，请先查看 Outlook 已发送", unknown=True) from None
        raise OutlookError(f"微软服务拒绝请求（{e.code}）") from None
    except (OSError, HTTPException, ValueError):
        if sending:
            raise OutlookError("发送结果未确认，请先查看 Outlook 已发送", unknown=True) from None
        raise OutlookError("暂时无法连接微软服务，请稍后再试") from None


def _path(cfg):
    return config.KEYS / f"{cfg.user}.outlook.json"


def _load(cfg):
    try:
        data = json.loads(_path(cfg).read_text(encoding="utf-8"))
        if isinstance(data, dict) and all(isinstance(data.get(k, ""), str)
                                         for k in ("address", "client_id", "refresh_token")):
            return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    raise OutlookError("无法读取本机 Outlook 配置，请检查文件权限")


@contextmanager
def _locked(cfg):
    """与命令行 pull 共用同一把锁，刷新令牌时不允许另一个进程切换或断开账号。"""
    with _lock:
        try:
            path = _path(cfg)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with path.with_suffix(".lock").open("a+b") as fd:
                oslib.lock(fd.fileno())
                yield
        except OSError:
            raise OutlookError("无法更新本机 Outlook 配置，请检查文件权限") from None


def _save(cfg, data):
    path = _path(cfg)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            json.dump(data, tmp)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _client(cfg, data):
    return (data.get("client_id") or cfg.extra.get("outlook", {}).get("client_id")
            or os.environ.get("ME_OUTLOOK_CLIENT_ID") or "")


def status(cfg):
    path = _path(cfg)
    try:
        data = _load(cfg) if not cfg.guest else {}
        error = _errors.get(path, "")
    except OutlookError as e:
        data, error = {}, str(e)
    flow = _pending.get(path)
    if flow and flow["expires"] <= time.monotonic():
        error, flow = EXPIRED, None
    browser = data.get("mode") == "browser" and not data.get("refresh_token")
    connected = bool(data.get("address") and (browser or data.get("refresh_token")))
    mode = "graph" if data.get("refresh_token") else "browser"
    return {"connected": connected, "mode": mode, "browser_ready": bool(browser and outlook_chrome.connected()),
            "enabled": connected and data.get("enabled") is True,
            "address": data.get("address", ""), "client_id": _client(cfg, data),
            "pending": bool(flow), "error": error}


def _begin(cfg, client, port):
    if _load(cfg).get("mode") == "browser":
        raise OutlookError("请先断开 Outlook 网页连接")
    if not isinstance(client, str):
        raise OutlookError("请填写应用程序 ID")
    cid = client.strip() or _client(cfg, _load(cfg))
    if not isinstance(cid, str) or not CLIENT.fullmatch(cid):
        raise OutlookError("请填写微软应用程序（客户端）ID，无需密钥")
    path = _path(cfg)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = {"client_id": cid, "redirect_uri": f"http://localhost:{port}{CALLBACK}",
              "scope": SCOPES, "response_type": "code", "response_mode": "query",
              "prompt": "select_account", "state": secrets.token_urlsafe(32),
              "code_challenge_method": "S256", "code_challenge": challenge}
    _pending[path] = {**params, "code_verifier": verifier, "expires": time.monotonic() + 600}
    _errors.pop(path, None)
    return {"ok": True, "url": LOGIN + "/authorize?" + urlencode(params)}


def change(cfg, action, body, port):
    path = _path(cfg)
    try:
        if cfg.guest:
            raise OutlookError("借用的工作台不支持本机微软登录")
        with _locked(cfg):
            if action == "login":
                return _begin(cfg, body.get("client_id", ""), port)
            data = _load(cfg)
            if action == "disconnect":
                _save(cfg, {"client_id": _client(cfg, data)})
                if data.get("mode") == "browser":
                    outlook_chrome.disconnect()
            elif action == "enable" and isinstance(body.get("enabled"), bool) and (data.get("refresh_token") or data.get("mode") == "browser"):
                _save(cfg, {**data, "enabled": body["enabled"]})
                if data.get("mode") == "browser" and not body["enabled"]:
                    outlook_chrome.disconnect()
            else:
                raise OutlookError("请先登录 Outlook，再切换同步")
            for table in (_pending, _errors, _cache):
                table.pop(path, None)
            return {"ok": True}
    except OutlookError as e:
        return {"ok": False, "error": str(e)}


def _exchange(fields):
    res = _request(LOGIN + "/token", {**fields, "scope": SCOPES})
    if not isinstance(res.get("access_token"), str) or not res["access_token"]:
        raise OutlookError("微软未返回授权，请重新登录")
    if not isinstance(res.get("expires_in"), int) or res["expires_in"] <= 0:
        raise OutlookError("微软授权已过期，请重新登录")
    if "scope" in res:
        granted = {s.rpartition("/")[2].lower() for s in str(res["scope"]).split()}
        if not {"user.read", "mail.read", "mail.send"} <= granted:
            raise OutlookError("微软账号缺少所需的邮件权限，请检查应用设置并重新授权")
    return res


def _remember(cfg, data, tokens):
    refresh = tokens.get("refresh_token") or data.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise OutlookError("未获得离线授权，请重新登录")
    if refresh != data.get("refresh_token"):
        _save(cfg, {**data, "refresh_token": refresh})
    _cache[_path(cfg)] = (refresh, tokens["access_token"], time.monotonic() + tokens["expires_in"] - 120)
    return tokens["access_token"]


def _connect(cfg, flow, args):
    if "error" in args or not args.get("code"):
        raise OutlookError("微软登录已取消或未获授权")
    tokens = _exchange({"grant_type": "authorization_code", "code": args["code"][0],
                        **{k: flow[k] for k in ("code_verifier", "redirect_uri", "client_id")}})
    profile = _request(GRAPH + "/me?$select=id,mail,userPrincipalName", token=tokens["access_token"])
    address = profile.get("mail") or profile.get("userPrincipalName")
    if not isinstance(address, str) or not mail_settings.ADDR_RE.fullmatch(address):
        raise OutlookError("无法确认 Outlook 邮箱地址")
    address = address.lower()
    if address == mail_settings.load(cfg)["address"]:
        raise OutlookError("这个地址已作为主邮箱使用")
    if _load(cfg).get("mode") == "browser" or _load(cfg).get("address", address) != address:
        raise OutlookError("登录的账号与已连接邮箱不一致，换号前请先断开")
    _remember(cfg, {"enabled": True, "address": address, "client_id": flow["client_id"]}, tokens)


def callback(cfg, query):
    try:
        args = parse_qs(query, max_num_fields=12)
    except ValueError:
        return EXPIRED
    path = _path(cfg)
    with _lock:
        flow = _pending.get(path)
        if cfg.guest or not flow or args.get("state") != [flow["state"]] or time.monotonic() >= flow["expires"]:
            return EXPIRED
        try:
            with _locked(cfg):
                _connect(cfg, flow, args)
            _errors.pop(path, None)
            return "Outlook 连接成功，可以关闭本页并返回 me"
        except OutlookError as e:
            _errors[path] = str(e)
            return str(e)
        finally:
            _pending.pop(path, None)


def _access(cfg, address):
    with _locked(cfg):
        data = _load(cfg)
        if (cfg.guest or data.get("enabled") is not True or data.get("address") != address
                or not data.get("refresh_token")):
            raise OutlookError("Outlook 已暂停、断开或账号已更换，请检查设置")
        refresh, token, expires = _cache.get(_path(cfg), ("", "", 0))
        if refresh == data["refresh_token"] and time.monotonic() < expires:
            return token
        tokens = _exchange({"grant_type": "refresh_token", "client_id": data["client_id"],
                            "refresh_token": data["refresh_token"]})
        return _remember(cfg, data, tokens)


def graph(cfg, address, path):
    if not path.startswith("/me/") or ".." in path.split("?")[0] or re.search(r"[\s\\#]", path):
        raise OutlookError("Outlook 请求地址无效")
    try:
        return _request(GRAPH + path, token=_access(cfg, address))
    except OutlookError:
        _cache.pop(_path(cfg), None)
        raise


def send(cfg, address, mime_bytes):
    data = base64.b64encode(mime_bytes)
    if len(data) >= 4 * 1024 * 1024:
        raise OutlookError("邮件过大，请改在 Outlook 发送")
    _request(GRAPH + "/me/sendMail", data, _access(cfg, address), sending=True)
