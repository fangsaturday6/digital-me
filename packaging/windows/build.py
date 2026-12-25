"""在 Mac 或 Linux 上打 Windows 安装包：python packaging/windows/build.py
产物 dist/me-windows-<日期>.zip：解压后双击「安装.cmd」。里面带 Python、依赖（含 Claude Code）、浏览器工具，对方电脑上什么都不用先装。

node.exe 要从 nodejs.org 下（约 80 MB，核对官方校验值）；加 --no-node 就不带，那样「专用浏览器窗口」要对方自己装 Node 才能用。
每个人的东西（users/ 下除 example 外）绝不进包：最后逐个核对。"""
import argparse
import hashlib
import shutil
import subprocess
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
PY = "3.12.10"      # 最后一个有 Windows 嵌入包的 3.12
PY_SHA = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"
NODE = "22.21.1"
PLAYWRIGHT_MCP = "0.0.88"
CACHE, OUT = ROOT / "build" / "cache", ROOT / "build" / "me-windows"


def get(url, name, sha):
    p = CACHE / name
    if not p.exists():
        print("下载", url, flush=True)
        CACHE.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(url, timeout=60) as r, open(p.with_suffix(".part"), "wb") as f:
            shutil.copyfileobj(r, f)
        p.with_suffix(".part").rename(p)
    got = hashlib.sha256(p.read_bytes()).hexdigest()
    if got != sha:
        raise SystemExit(f"{name} 校验值对不上，删掉 {p} 再试")
    return p


def node_sha():
    with urllib.request.urlopen(f"https://nodejs.org/dist/v{NODE}/SHASUMS256.txt", timeout=30) as r:
        return next(x.split()[0] for x in r.read().decode().splitlines() if x.endswith(" win-x64/node.exe"))


def run(*cmd, **k):
    subprocess.run([str(c) for c in cmd], check=True, **k)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-node", action="store_true")
    a = ap.parse_args()
    shutil.rmtree(OUT, ignore_errors=True)
    rt = OUT / "runtime"
    rt.mkdir(parents=True)
    with zipfile.ZipFile(get(f"https://www.python.org/ftp/python/{PY}/python-{PY}-embed-amd64.zip", f"python-{PY}-embed-amd64.zip", PY_SHA)) as z:
        z.extractall(rt / "python")
    (rt / "python" / "python312._pth").write_text("python312.zip\n.\n..\\pkgs\n..\\..\nimport site\n", encoding="utf-8")   # 嵌入版只认这里写的目录
    print("装 Windows 版依赖", flush=True)
    req = CACHE / "requirements.txt"
    run("uv", "export", "--quiet", "--frozen", "--no-dev", "--no-hashes", "-o", req, cwd=ROOT, stdout=subprocess.DEVNULL)
    run("uv", "pip", "install", "--quiet", "--python-platform", "windows", "--python-version", "3.12", "--only-binary", ":all:",
        "--target", rt / "pkgs", "-r", req)
    # 嵌入版不处理 pkgs 里的 .pth，pywin32 就找不到自己的 DLL：启动时补上
    (rt / "pkgs/sitecustomize.py").write_text("import os, site\nsite.addsitedir(os.path.dirname(os.path.abspath(__file__)))\n", encoding="utf-8")
    if not (rt / "pkgs/claude_agent_sdk/_bundled/claude.exe").exists():
        raise SystemExit("依赖里没有 Windows 版的 claude.exe")
    print("装浏览器工具", flush=True)
    run("npm", "install", "--silent", "--no-package-lock", "--ignore-scripts", "--omit=optional", "--prefix", rt, f"@playwright/mcp@{PLAYWRIGHT_MCP}")
    if not a.no_node:
        shutil.copyfile(get(f"https://nodejs.org/dist/v{NODE}/win-x64/node.exe", f"node-{NODE}.exe", node_sha()), rt / "node.exe")
    shutil.copytree(ROOT / "core", OUT / "core", ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
    shutil.copytree(ROOT / "users/example", OUT / "users/example", ignore=shutil.ignore_patterns("data", "memory", "claude", ".*"))
    shutil.copyfile(ROOT / "LICENSE", OUT / "LICENSE")
    ver = time.strftime("%Y%m%d")
    (OUT / "VERSION").write_text(ver, encoding="utf-8")
    for f in ("install.ps1", "uninstall.ps1"):      # 带 BOM：老版 PowerShell 不带就按本地编码读，中文会坏
        (OUT / f).write_text((HERE / f).read_text(encoding="utf-8").replace("\n", "\r\n"), encoding="utf-8-sig", newline="")
    for name, f in (("安装.cmd", "install.ps1"), ("卸载.cmd", "uninstall.ps1")):
        (OUT / name).write_bytes(f'@echo off\r\npowershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0{f}"\r\nif errorlevel 1 pause\r\n'.encode())
    check()
    dist = ROOT / "dist" / f"me-windows-{ver}.zip"
    dist.parent.mkdir(exist_ok=True)
    dist.unlink(missing_ok=True)
    with zipfile.ZipFile(dist, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for p in sorted(OUT.rglob("*")):
            if p.is_file():
                z.write(p, "me/" + p.relative_to(OUT).as_posix())
    print(f"好了：{dist}（{dist.stat().st_size / 1e6:.0f} MB）")


def check():
    """核对包里没有别人的东西、没有 Mac 的程序文件。"""
    left = [p.name for p in (OUT / "users").iterdir() if p.name != "example"]
    bad = [p for p in OUT.rglob("*") if p.suffix in (".so", ".dylib") or p.name.endswith((".env", ".sites.json", ".db", ".sqlite"))]
    if left or bad:
        raise SystemExit(f"包里混进了不该有的：{left or bad[:5]}")


if __name__ == "__main__":
    main()
