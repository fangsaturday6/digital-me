# 第 4、5 阶段：记忆和每夜整理（2026-12-11）

依据：`docs/ALWAYS-ON.md` 6.1–6.4、10 第 2 条（框架 auto memory、去掉程序门槛）。

## 第 4 阶段：记忆
- 办理对话用框架的 auto memory：`autoMemoryEnabled = true`、`autoMemoryDirectory = users/<人>/memory/`，索引 `MEMORY.md` 由框架自动带上。
- 记忆不再拼进系统提示当「照着办」（去掉 `asks_block`、按关键词挑记忆的 `relevant`）；系统提示只讲记忆在哪、记什么、
  「记忆是以前的经验，不是规定，和这次实际对不上以这次为准并改对」。分拣 run 同样只把记忆目录当资料。
- 办理对话直接用 Read/Write/Edit 读写记忆目录（闸门放行，`.git`、锁文件除外）；`remember` 不再等本人点（去掉 Q55 门槛）。
- 「最近告诉过本人的」：`notify.send` 发出后记进 `told` 表（留 3 天），分拣和办理的资料里都带上，免得同一件事反复提醒。
- 办理对话加 `search_history`（和分拣共用 `sort.history`）。
- 没做：`CLAUDE.md` 文件和进度文件。规则（`rules.block`）仍由程序放进系统提示，效果和 CLAUDE.md 一样；
  进度由 `progress` 工具 + 办理记录承担。两者都是换载体，放到拆旧时一起看。

## 第 5 阶段：每夜整理（`core/dream.py`）
- serve 的调度线程每天 3 点后（`[dream] hour`）、没在办事时跑一次；当天没办过事、本人没改过东西就跳过，不调模型。
- 资料：当天的办理记录（每次对话一个文件）、本人的改动和驳回；记忆目录可读写、技能只读；`search_history` 查原文。
- 它自己纠错、合并去重、理索引、把坑和纠正记下来；改技能只能 `propose_rule` / `propose_skill`，本人点了才改。
- 版本：记忆目录是 git 仓库（serve 启动时建）。整理前先把白天记下的存一版，整理完再存一版。
  页面「记忆」页右下角按钮：整理过显示「昨晚整理了 N 处」，点开「记忆的版本」弹框，每版能看改了哪几条、展开看改动、两次点击退回。
  接口：`GET /api/memory/versions`、`GET /api/memory/versions/<版本>`、`POST /api/memory/versions/<版本>/revert`。
- 新路（`[sort] engine = "run"`）下拉取进程不再跑 `tidy` 和 `distill` 的规则/新技能，只留「可以放权了吗」的提议。
