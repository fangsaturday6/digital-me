"""python -m core --user <名字> pull|serve|items|cards|proposals|remember "一句话"|memory|memory-done <名字>|dream（整理一次记忆）|memory-edit <名字> '{"text":"…"}'|import-claude-memory <目录>|report
python -m core start（双击打开用：没人就先开通，有人就都起着）
python -m core --user <新用户> init --me 姓名 [--at @姓名 ...] [--creds 路径 ...]
python -m core --user <名字> observe [--days 30] [--retry] | bootstrap | publish-card <技能名> [--yes --hash <sha>] [--replace]"""
import argparse
import json
import sys
import os
import time

from . import cards as cards_mod
from . import config, connectors, engine, feedback, llm, onboard, pipeline, proposals, report, store, team, web
from . import memory as memory_mod
from . import claude_home, dream, outbox, perms
from . import sort as sort_mod


def main(argv=None):
    if (argv if argv is not None else sys.argv[1:])[:1] == ["start"]:   # 双击打开的入口：不用给用户名
        from . import start
        return start.main(show="--quiet" not in (argv or sys.argv))
    ap = argparse.ArgumentParser(prog="python -m core", description="me：每个人的数字分身")
    ap.add_argument("--user", required=True, help="users/ 下的目录名")
    ap.add_argument("cmd", choices=["pull", "serve", "items", "cards", "proposals",
                                    "remember", "memory", "memory-done", "memory-edit", "dream", "import-claude-memory", "report",
                                    "init", "observe", "bootstrap", "publish-card", "go", "recall"])
    ap.add_argument("arg", nargs="?", help="remember 的那句话、memory-done 的记忆名字、import-claude-memory 的目录，publish-card 的技能名，go 的事项编号")
    ap.add_argument("text", nargs="?", help="say：要发的话；submit：网站域名")
    ap.add_argument("what", nargs="?", help="submit：要提交什么；say：收件人")
    ap.add_argument("--me", help="init：本人姓名")
    ap.add_argument("--at", action="append", default=[], help="init：群里 @本人 的写法，可以写多次")
    ap.add_argument("--creds", action="append", default=[], help="init：凭据文件路径，可以写多次")
    ap.add_argument("--days", type=int, default=30, help="observe：往前拉几天")
    ap.add_argument("--retry", action="store_true", help="observe：只重拉上次失败的窗口")
    ap.add_argument("--yes", action="store_true", help="publish-card：确认发布（要同时带 --hash）")
    ap.add_argument("--replace", action="store_true", help="publish-card：覆盖团队里的同名技能")
    ap.add_argument("--hash", help="publish-card：预览时给出的 hash，内容变了就不发布")
    a = ap.parse_args(argv)
    llm.isolate_token()   # 不把启动环境的 Claude 令牌传给其他进程
    if not 1 <= a.days <= 90:
        ap.error("--days 只能是 1 到 90")
    if a.cmd == "init":   # 新用户的目录还不存在，不能先 config.load
        if not a.me:
            ap.error("init 要用 --me 写本人姓名")
        print(json.dumps(onboard.init(config.ROOT, a.user, a.me, at_me=a.at, creds_files=a.creds), ensure_ascii=False))
        return
    try:
        cfg = config.load(a.user)
    except ValueError as e:
        ap.error(f"用户名不对：{e}")
    except FileNotFoundError:
        ap.error(f"没有这个用户：{a.user}（先用 init 开通）")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    engine.prepare(cfg)
    conns = connectors.build(cfg)
    ask = engine.ask(cfg)   # 每次现看用哪个模型

    def log(s):
        print(time.strftime("%H:%M:%S"), s, flush=True)

    if a.cmd == "dream":   # 手动整理一次记忆（不看今天整理过没有）
        print(dream.Dreamer(cfg, log=log).run() or "没改")
        return
    if a.cmd == "pull":
        all_cards, card_errors = cards_mod.load_for(cfg)
        pipeline.run_pull(cfg, conns, all_cards, ask, log, card_errors=card_errors)
    elif a.cmd == "serve":   # 一个进程全包：网页、拉取（每 2 分钟）、分拣、办理、每夜整理记忆、早上日报
        sys.stdout.reconfigure(line_buffering=True, encoding="utf-8")   # 日志写进 launchd 的日志文件，不要攒在缓冲里
        app = web.App(cfg, conns, ask)
        srv = web.make_server(app)      # 先占住端口：起不来就别开后台线程
        app.talks.sorter = sort_mod.Sorter(cfg, conns, log=log, wake=app.talks.wake)
        app.talks.dreamer = dream.Dreamer(cfg, log=log)
        try:
            dream.ensure_repo(cfg)   # 记忆目录留版本：现状先存一版
        except Exception as e:  # noqa: BLE001
            log(f"记忆目录留版本没开起来：{e}")
        try:   # 每人的 Claude 目录：权限规则（第一次建时搬旧授权和技能放权）、指令 CLAUDE.md
            perms.load(cfg)
            if engine.name(cfg) not in engine.LOCAL_AGENTS and not engine.paused(cfg):
                claude_home.sync(cfg)
        except Exception as e:  # noqa: BLE001
            log(f"Claude 目录没建好：{e}")
        app.talks.recover()
        app.talks.start_loop()
        outbox.Dispatcher(cfg, conns, log=log, wake=app.talks.wake).start()   # 没发出去的重发、夜里攒的提醒
        pipeline.Puller(cfg, conns, ask, log=log, wake=app.talks.wake).start()
        srv.serve_forever()
    elif a.cmd == "items":
        con = store.connect(cfg.db_path)
        print(json.dumps({"state": web.state_json(con, cfg), "items": [
            {k: v for k, v in i.items() if k != "msgs"} for i in web.items_json(con, cfg) if i["status"] == "open"]},
            ensure_ascii=False, indent=1))
    elif a.cmd in ("observe", "bootstrap"):   # 和拉取共用一把锁，不会同时写库
        fd = pipeline._lock(cfg.data_dir / "pull.lock")
        if fd is None:
            print("拉取正在跑，稍后再试")
            return
        try:
            if a.cmd == "observe":
                r = onboard.observe(cfg, conns, days=a.days, retry=a.retry, sleep=time.sleep, log=log)
            else:
                con = store.connect(cfg.db_path)
                r = onboard.bootstrap(con, cfg, ask, int(time.time()), log)
            print(json.dumps(r, ensure_ascii=False))
        finally:
            os.close(fd)
    elif a.cmd == "publish-card":
        if not a.arg:
            ap.error("publish-card 要给技能名")
        if a.yes and not a.hash:
            print("发布要先看预览：不带 --yes 跑一次，再用 --yes --hash <预览里的 hash> 发布")
            return
        con = store.connect(cfg.db_path)
        r = team.publish(cfg, a.arg, yes=a.yes, replace=a.replace, con=con, expect_hash=a.hash)
        if a.yes or not r["ok"]:
            print(json.dumps(r, ensure_ascii=False))
        else:
            print(r["preview"])
            print("---- 替换了 ----")
            print("\n".join(f"{k}: {v}" for k, v in r["replaced"].items()) or "（没有）")
            print(r["note"])
            print("hash: " + r["hash"])
    elif a.cmd == "go":   # 去办：交给正在跑的服务，办理对话都住在它里面
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{cfg.port}/api/items/{a.arg}/go", method="POST",
                                     data=json.dumps({"text": a.text or ""}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                print(r.read().decode())
        except OSError as e:
            print(json.dumps({"ok": False, "error": "本机服务没开" if not hasattr(e, "code") else "找不到这条"},
                             ensure_ascii=False))
    elif a.cmd == "recall":   # 按名字或关键词查记忆
        print(json.dumps(memory_mod.search(cfg, a.arg or ""), ensure_ascii=False, indent=1))
    elif a.cmd == "remember":
        r = web.remember(cfg, a.arg)
        print(json.dumps(r, ensure_ascii=False))
    elif a.cmd == "memory":
        print(json.dumps(web.memory_json(cfg), ensure_ascii=False, indent=1))
    elif a.cmd == "memory-done":   # 和网页侧栏"办完了"一样：记忆标完成，跟进待办一起关
        con = store.connect(cfg.db_path)
        ok = bool(a.arg) and memory_mod.close_commitment(con, cfg, a.arg, "done")
        print(json.dumps({"ok": True} if ok else {"ok": False, "error": "找不到这条记忆"}, ensure_ascii=False))
    elif a.cmd == "memory-edit":   # 和网页"编辑"一样：人 部门/角色/偏好/备注，事实 text，等别人 what/due
        try:
            fields = json.loads(a.text or "")
        except ValueError:
            fields = None
        print(json.dumps(memory_mod.edit(cfg, a.arg or "", fields, time.strftime("%Y-%m-%d")), ensure_ascii=False))
    elif a.cmd == "import-claude-memory":
        if not a.arg:
            ap.error("import-claude-memory 要给一个目录")
        n = memory_mod.import_dir(cfg, a.arg)
        print(f"导入 {n} 条")
    elif a.cmd == "report":   # 手动出一次日报（serve 每天 08:30 自己出）：写进发件箱、交到页面，再打印全文
        con = store.connect(cfg.db_path)
        now = int(time.time())
        print(report.publish(con, cfg, now, conns=conns))
        for r in con.execute("select * from outbox where kind='digest' and status='retry'").fetchall():   # 不等 serve
            report.deliver(con, cfg, r, now, conns=conns)
    elif a.cmd == "proposals":
        con = store.connect(cfg.db_path)
        print(json.dumps(proposals.list_open(con), ensure_ascii=False, indent=1))
    else:
        con = store.connect(cfg.db_path)
        print(json.dumps(feedback.stats(con, cards_mod.load_for(cfg)[0], cfg), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
