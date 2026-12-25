"""双击就能用的入口（DESIGN Q74）：python -m core start。

- 这台电脑还没有人：先开引导页，填云坊 Key，核对出是谁，建好目录。
- 有人了：把没停用的人各起一个 serve，退了就再起；新建、停用的人几秒内跟上。
Windows 靠它常驻（登录时自动起）；Mac 上主人照旧用 launchd，新同事也可以直接用它。同一台电脑只跑一个。"""
import json
import os
import re
import subprocess
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import account, humans, onboard, oslib, settings
from . import config as config_mod

PAGE = Path(__file__).resolve().parent / "webui" / "setup.html"
RESTART = 5


def create(root, key, call=account.people.call):
    """用云坊 Key 建第一个人（电脑主人）。返回 {ok, port} 或给人看的错误。"""
    key = str(key or "").strip()
    if not account.KEY_RE.fullmatch(key):
        return {"ok": False, "error": "Key 的格式不对"}
    blank = config_mod.Config(user="setup", me="", home=Path(root), data_dir=Path(root))
    err, info = account.whoami(blank, key, call)
    if err:
        return {"ok": False, "error": err}
    no, name = str(info.get("work_code") or ""), str(info.get("name") or "").strip()
    if not humans.NO_RE.fullmatch(no) or not name:
        return {"ok": False, "error": "这个 Key 查不到是谁"}
    user = no.lower()
    r = onboard.init(root, user, name, at_me=(f"@{name}",))
    if not r["ok"]:
        return r
    cfg = config_mod.load(user, root=root)
    account.write_keys(cfg, {"BFF_KEY": key})
    settings.update(cfg, employee_no=no, setup="engine", verified={"bff": account._fp(key), "qw": str(info.get("qw_id") or "")})
    return {"ok": True, "port": r["port"], "user": user}


def setup_server(root, port, call=account.people.call):
    """引导页。建好以后 srv.made 里有结果，由外面关掉它、把端口让给 serve。"""
    made, lock = threading.Event(), threading.Lock()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _out(self, code, body, kind):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, d, code=200):
            self._out(code, json.dumps(d, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _ok(self):
            hosts = (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")
            return self.headers.get("Host") in hosts and self.headers.get("Origin") in (None, *("http://" + h for h in hosts))

        def do_GET(self):
            if not self._ok():
                return self._json({"error": "forbidden"}, 403)
            if self.path.split("?")[0] == "/":
                return self._out(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            self._json({"setup": True} if self.path == "/api/state" else {"error": "not found"}, 200 if self.path == "/api/state" else 404)

        def do_POST(self):
            if not self._ok() or not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._json({"error": "forbidden"}, 403)
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10_000)))
                key = body["key"]
            except (ValueError, KeyError, TypeError):
                return self._json({"ok": False, "error": "请求格式不对"}, 400)
            if self.path != "/api/setup":
                return self._json({"error": "not found"}, 404)
            with lock:
                r = {"ok": True} if made.is_set() else create(root, key, call)
            self._json(r)
            if r["ok"]:
                made.set()

    class S(ThreadingHTTPServer):
        allow_reuse_address = not oslib.WIN
        daemon_threads = True

    srv = S(("127.0.0.1", port), H)
    srv.made = made
    return srv


def _env():
    """子进程的环境：安装包带的 node 也放进 PATH。"""
    rt = config_mod.ROOT / "runtime"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    if rt.is_dir():
        env["PATH"] = str(rt) + os.pathsep + env.get("PATH", "")
    return env


def spawn(cfg):
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    log = open(cfg.data_dir / "serve.log", "a", encoding="utf-8")      # noqa: SIM115  交给子进程用
    try:
        return subprocess.Popen([*oslib.python(), "-m", "core", "--user", cfg.user, "serve"], cwd=config_mod.ROOT, env=_env(),
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, **oslib.quiet())
    finally:
        log.close()


class Keeper:
    """看着每个人的 serve。别处（launchd）已经起着的不管。"""

    def __init__(self, root=None, spawn_fn=spawn, state=humans._state):
        self.root, self.spawn, self.state, self.procs, self.at = root, spawn_fn, state, {}, {}

    def step(self, now=None):
        now = now or time.time()
        want = {c.user: c for c in humans.users(self.root) if not settings.load(c)["disabled"]}
        for u in [u for u in self.procs if u not in want]:
            oslib.end(self.procs.pop(u))
        for u, c in want.items():
            p = self.procs.get(u)
            if p and p.poll() is None:
                continue
            if now - self.at.get(u, 0) < RESTART or (not p and self.state(c)):
                continue
            self.procs[u], self.at[u] = self.spawn(c), now

    def stop(self):
        for p in self.procs.values():
            oslib.end(p)


def open_page(port, wait=40, state=None, browser=webbrowser.open):
    """等页面能打开了再开浏览器。"""
    import urllib.request
    for _ in range(wait):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1) as r:
                if r.status == 200:
                    break
        except OSError:
            time.sleep(0.5)
    return browser(f"http://127.0.0.1:{port}/")


def _owner(root):
    us = humans.users(root)
    return next((c for c in us if not c.guest), us[0] if us else None)


def main(show=True):
    root = config_mod.ROOT
    (root / "users").mkdir(exist_ok=True)
    fd = os.open(root / "users" / ".start.lock", os.O_CREAT | os.O_RDWR, 0o600)
    c = _owner(root)
    try:
        oslib.lock(fd, wait=False)
    except BlockingIOError:      # 已经开着：只把页面打开
        return open_page(c.port if c else onboard.FIRST_PORT)
    if not c:
        port = onboard.FIRST_PORT
        while onboard._taken(port):
            port += 1
        srv = setup_server(root, port)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        webbrowser.open(f"http://127.0.0.1:{port}/")
        srv.made.wait()
        time.sleep(1)      # 让最后那个回复发完
        srv.shutdown()
        srv.server_close()
        c = _owner(root)
        if c.port != port:      # 页面在原地等着，端口要对得上
            p = c.home / "config.toml"
            p.write_text(re.sub(r"(?m)^port = \d+", f"port = {port}", p.read_text(encoding="utf-8")), encoding="utf-8")
    elif show:
        threading.Thread(target=open_page, args=(c.port,), daemon=True).start()
    k = Keeper()
    try:
        while True:
            k.step()
            time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        k.stop()
