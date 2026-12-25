"""各系统不一样的几件小事放这里：文件锁、后台起程序、本机服务的常驻。别处不写 if 是不是 Windows。"""
import os
import subprocess
import sys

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


def detached():
    """起一个不跟着本进程一起退的程序，Popen 用的参数。"""
    return {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if WIN else {"start_new_session": True}


def quiet():
    """起后台子进程用的参数：Windows 上不弹黑窗口（它再起的子进程也不弹）。"""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if WIN else {}


def python():
    """起后台子进程用的 Python；双击打开时本进程是 pythonw，子进程要有正常的输出，换成 python。"""
    return [os.path.join(os.path.dirname(sys.executable), "python.exe") if WIN else sys.executable, "-X", "utf8"]


def end(proc):
    """停掉一个子进程，连它起的一起。"""
    if WIN:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=20, **quiet())
    else:
        proc.terminate()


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


def activate_chrome(home):
    """macOS 上激活标签页还不够。按专用资料目录的锁找到对应进程，避免唤起日常 Chrome。"""
    if sys.platform != "darwin":
        return True
    pid = os.readlink(home / "SingletonLock").rpartition("-")[2]
    if not pid.isdecimal() or not 0 < int(pid) < 2**31:
        return False
    script = """
    ObjC.import('AppKit')
    function run(args) {
        const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(args[0]))
        if (!app || ObjC.unwrap(app.bundleIdentifier) !== 'com.google.Chrome') return false
        app.unhide
        return app.activateWithOptions(3)
    }"""
    r = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script, pid],
                       capture_output=True, text=True, timeout=5, check=False)
    return r.returncode == 0 and r.stdout.strip() == "true"


def open_path(p, show_only=False):
    """用默认程序打开；show_only：只在文件夹里指出来。"""
    if not WIN:
        subprocess.run(["open", "-R", str(p)] if show_only else ["open", str(p)], check=False, timeout=10)
    elif show_only:
        subprocess.Popen(f'explorer /select,"{p}"')
    else:
        os.startfile(str(p))      # noqa: S606


TOAST = r"""
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $x.GetElementsByTagName('text')
$null = $t.Item(0).AppendChild($x.CreateTextNode($env:ME_TITLE)); $null = $t.Item(1).AppendChild($x.CreateTextNode($env:ME_BODY))
$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""


def toast(title, body, runner):
    """Windows 的系统通知。文字走环境变量，不拼进脚本。"""
    return runner(["powershell", "-NoProfile", "-NonInteractive", "-Command", TOAST], check=False, timeout=15, capture_output=True,
                  creationflags=subprocess.CREATE_NO_WINDOW, env={**os.environ, "ME_TITLE": title, "ME_BODY": body})
