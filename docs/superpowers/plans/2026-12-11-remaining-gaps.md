# 补完各阶段延后的九项（2026-12-11）

## 做了什么

| # | 项 | 落在哪 |
|---|---|---|
| 1 | 只推「等批准」「出错了」 | `notify.send(kind=)`：`ask`/`error` 才推，其余记一行 `outbox(kind=notify,status=quiet)` 进日报；页面点开提醒记 `opened_at`，日报底下有近 7 天推送统计 |
| 2 | 日报走发件箱 | `report.publish` 写 `outbox(kind=digest)`，`outbox.tick` → `report.deliver` 存好再发一条不推送的「日报好了」 |
| 3 | 权限规则 | 新 `core/perms.py`（合并原 `look`/`grants`/`talk_hook`）；规则在 `users/<人>/claude/permissions.json`，`{allow, ask, deny, kinds}`；第一次读时把旧 `grants` 表和技能 `level` 迁成规则 |
| 4 | 去掉卡的 level 和 `gate.py` | `cards.py` 不再认 level，迁移时 `strip_level` 去掉技能文件里的这一行；放权 = `Start(技能)` 规则 |
| 5 | CLAUDE.md、进度文件 | `core/claude_home.py` 把个人档案 + RULES.md 写成 `users/<人>/claude/CLAUDE.md` 并放进各 run 的系统提示；`core/progress.py`：`progress` 工具写 `memory/progress/<编号>.md`（状态、做完了、还剩、坑、下一步），接着办时带上，每夜整理补漏 |
| 6 | 去掉 items 的 `merged` | 新表 `item_parts`（并进来的那几段 = 会话绑定），启动时把旧的 `status='merged'` 行挪过去；合并、拆开、办理资料、会议原话、邮件找信都改读这张表 |
| 7 | memory.py 瘦身 | 删掉没人用的 `prune`、`relevant`、`prompt_block`、`asks*`、`is_stale`、`rebuild_index` 等（964 → 约 820 行） |
| 8 | 「以后这类直接办」 | 原样采纳满 10 次的技能，草稿和事情详情上出按钮 `<事情>-always` → `POST /api/cards/<技能>/auto {on:true}`；技能页同一开关 `card-<名字>-auto` |
| 9 | 每人 `CLAUDE_CONFIG_DIR` | 分拣、每夜整理、借住的人的办理对话用 `users/<人>/claude/`；会话第一次定下用哪个目录，记在 `talks.home` |

## 和设计不一样的地方

- **主人的办理对话留在默认 Claude 目录。** 实测单独的 `CLAUDE_CONFIG_DIR` 会丢掉 claude.ai 登录（`claude auth status` 为 `loggedIn: false`），而平时的 Chrome 模式靠这个登录。
- **CLAUDE.md 由程序读进系统提示**，没用 `setting_sources`：免得把本机其他项目的设置一起带进来。
- **只把 deny 规则交给框架**（每次 run 的 settings），放行仍由进程内闸门判断，好认 me 自己的 `Browser(site:)`、`Start()`、命令模板和硬边界。
- **旧授权里按「文件指纹」记的命令认不出原命令，迁移时丢掉**，下次再问一次。
- **分拣的 `notify_` 只进日报**，不再有「急事随时推」；急的应该是要本人批准的事，走 ask。
