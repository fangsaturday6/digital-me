"""一轮拉取：加锁 → 各来源拉取 → 在等的回复转给那件事 → 新消息写成事件交给分拣 run → 跟进、提醒 → 写状态。
serve 进程里的 Puller 每 2 分钟跑一轮，早上顺手出日报（常驻化第 6 阶段起不再用 launchd 的 pull、report 两个任务）。
判断都在 serve 的 run 里：分拣（core/sort.py）、办理（core/talk.py）、每夜整理（core/dream.py）。"""
import os
import threading
import time
import traceback

from . import (
    actions,
    approval,
    connectors,
    engine,
    inbox,
    notify,
    oslib,
    settings,
    sort,
    store,
)
from . import memory as memory_mod


def _lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    try:
        oslib.lock(fd, wait=False)
    except OSError:
        os.close(fd)
        return None
    return fd


_notify = notify.send   # 测试里换成假的，免得真弹系统通知
PLACEHOLDER_ASK = "还没拟好稿，可以自己写"   # 和 triage 里拟稿失败的占位提醒同一句；占位不算急事
REMIND_WINDOW = 86400     # 一天内变动过的才提醒；上一轮没发出去的，这一轮还能补
NOTIFY_KEEP = 30 * 86400  # 去重标记留 30 天


def _remind(con, cfg, conns, now, log):
    """一天内出现的红线提醒、结果未确认的事项，各提醒本人一次（去重靠 notify 的 key，带 updated_at）。"""
    since = now - REMIND_WINDOW
    asks = con.execute("select id, title, ask, updated_at from items where kind='reply' and status='open' "
                       "and coalesce(ask,'')!='' and coalesce(ask,'')!=? and coalesce(archived,0)=0 "
                       "and updated_at>=?", (PLACEHOLDER_ASK, since)).fetchall()
    for r in asks:
        _notify(cfg, "要你拍板", f"{r['title']}：{r['ask']}", key=f"ask:{r['id']}:{r['updated_at']}",
                item=r["id"], con=con, conns=conns, log=log, kind="ask")
    unknown = con.execute("select id, title, source, updated_at from items where status='unknown' "
                          "and coalesce(archived,0)=0 and updated_at>=?", (since,)).fetchall()
    for r in unknown:
        _notify(cfg, "结果未确认", f"{r['title']}：发送结果没确认，去{connectors.app_of(r['source'])}里看一眼",
                key=f"unknown:{r['id']}:{r['updated_at']}", item=r["id"], con=con, conns=conns, log=log,
                kind="error")


def _clean_notify_marks(con, now):
    """notify:<key> 的值是发出时的时间戳（int 秒）；30 天前的删掉，免得 meta 越积越多。"""
    con.execute("delete from meta where k like 'notify:%' and cast(v as integer) < ?", (now - NOTIFY_KEEP,))


def run_pull(cfg, conns, all_cards, llm, log=print, now=None, card_errors=()):
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    if not settings.ready(cfg):
        log("账号没接好，或已停用")
        return None
    fd = _lock(cfg.data_dir / "pull.lock")
    if fd is None:
        log("上一轮还在跑，跳过")
        return None
    try:
        con = store.connect(cfg.db_path)
        try:
            now = int(now or time.time())
            actions.track_pending(con, conns, now, log)   # 暂停时也要把卡住的发送转成"结果未确认"
            con.commit()
            if store.meta_get(con, "paused") == "1":
                log("已暂停")
                return None
            notes = []
            for conn in conns.values():
                try:
                    errors = conn.pull(con, now, log)
                except Exception as e:  # noqa: BLE001
                    log(f"拉取 {conn.name} 出错：{e}")
                    errors = [f"异常：{e}"]
                notes.append(conn.explain(errors))
            store.meta_set(con, "last_pull", now)
            store.meta_set(con, "triage_error", engine.PAUSED if engine.paused(cfg) else "")
            con.commit()
            if "mail" in conns:
                try:
                    con.execute("begin immediate")
                    started = approval.route(con, cfg, now)
                    con.commit()
                    for tid in started:
                        log(f"审批邮件已核对，自动开办 {tid}")
                except Exception as e:  # noqa: BLE001
                    con.rollback()
                    log(f"审批邮件转办失败，保留常规分拣：{type(e).__name__}")
            try:   # 在等的人回话了：直接归到那件事，serve 里的 worker 一秒内接着办；不再分拣成新事情
                n = inbox.route_replies(con, now, cfg.me)
                con.commit()
                if n:
                    log(f"在等的回复 {n} 条，转给对应的事")
            except Exception as e:  # noqa: BLE001
                log(f"转回复出错：{e}")
                con.rollback()
            try:   # 新消息写成事件，serve 里的分拣 run 一秒内接着看（判断、回话、开办都在那边）
                n = sort.enqueue(con, cfg, conns, now)
                con.commit()
                if n:
                    log(f"新消息 {n} 条，交给分拣")
            except Exception as e:  # noqa: BLE001
                log(f"写事件出错：{e}")
                con.rollback()
            try:
                n = memory_mod.follow_ups(con, cfg, now) if settings.load(cfg)["todos"] else 0
                if n:
                    log(f"在办事项到期，新建跟进 {n} 条")
            except Exception as e:  # noqa: BLE001
                log(f"跟进检查出错：{e}")
                con.rollback()
            try:
                _remind(con, cfg, conns, now, log)
                _clean_notify_marks(con, now)
                con.commit()
            except Exception as e:  # noqa: BLE001
                log(f"提醒出错：{e}")
                con.rollback()
            msgs = [m for m in [store.meta_get(con, "triage_error", "")] + notes + list(card_errors) if m]
            store.meta_set(con, "last_error", "；".join(msgs))
            con.commit()
            return {"failed": [], "auto": []}
        finally:
            con.close()
    finally:
        os.close(fd)


REPORT_AT = (8, 30)   # 每天这个点以后的第一轮出日报


class Puller:
    """serve 进程里的拉取线程：每 [pull] every 秒（默认 120）拉一轮；拉完叫醒调度线程；每天早上出一次日报。"""

    def __init__(self, cfg, conns, llm, log=print, wake=lambda: None):
        self.cfg, self.conns, self.llm, self.log, self.wake = cfg, conns, llm, log, wake
        self.every = max(30, int(cfg.extra.get("pull", {}).get("every", 120)))

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="me-pull").start()

    def step(self, now=None):
        from . import cards as cards_mod
        all_cards, errors = cards_mod.load_for(self.cfg)
        run_pull(self.cfg, self.conns, all_cards, self.llm, log=self.log, now=now, card_errors=errors)
        self.wake()
        self.report(now)

    def report(self, now=None):
        from . import report
        now = int(now or time.time())
        lt = time.localtime(now)
        day = time.strftime("%Y-%m-%d", lt)
        con = store.connect(self.cfg.db_path)
        try:
            if (lt.tm_hour, lt.tm_min) < REPORT_AT or store.meta_get(con, "report:day") == day:
                return False
            store.meta_set(con, "report:day", day)
            con.commit()
            report.publish(con, self.cfg, now, conns=self.conns)
            self.log("日报出好了")
            return True
        finally:
            con.close()

    def _loop(self):
        time.sleep(5)   # 网页先起来
        while True:
            try:
                self.step()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            time.sleep(self.every)
