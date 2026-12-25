"""各系统不一样的几件小事放这里：文件锁、后台起程序、本机服务的常驻。别处不写 if 是不是 Windows。"""
import os
import subprocess

WIN = os.name == "nt"

if WIN:
    import msvcrt
    import time

    def lock(fd, wait=True):
        """独占锁。wait=False 时拿不到就抛 BlockingIOError。锁文件第 1 个字节；关掉 fd 就放开。"""
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if not wait:
                    raise BlockingIOError("锁着")
                time.sleep(0.05)
else:
    import fcntl

    def lock(fd, wait=True):
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))


def quiet():
    """起后台子进程用的参数：Windows 上不弹黑窗口（它再起的子进程也不弹）。"""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if WIN else {}


def posix(p, win=WIN):
    """路径写成权限规则里的样子：C:\\Users\\x → /c/Users/x（Claude Code 在 Windows 上也这么写）。别的系统原样。"""
    p = str(p)
    if not win:
        return p
    p = p.replace("\\", "/")
    return f"/{p[0].lower()}{p[2:]}" if len(p) > 1 and p[1] == ":" else p


def native(p, win=WIN):
    """posix() 的反过来。"""
    p = str(p)
    return f"{p[1].upper()}:{p[2:] or '/'}".replace("/", "\\") if win and len(p) > 1 and p[0] == "/" and p[1].isalpha() and p[2:3] in ("", "/") else p


def link_dir(link, src):
    """给目录建个入口。Windows 上普通用户不能建软链接，用目录联接（junction）。"""
    if WIN:
        import _winapi
        _winapi.CreateJunction(str(src), str(link))
    else:
        link.symlink_to(src)
