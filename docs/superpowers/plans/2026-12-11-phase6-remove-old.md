# 第 6 阶段：拆旧（2026-12-11）

## 删掉的
- 旧分拣：`core/triage.py`（单次调用分拣、「好，稍等」这类写死的规则、还没批的规则）、`core/closing.py`（判断办完没有）、
  `core/tidy.py`（记忆提议）；`distill.py` 只留「可以放权了吗」的提议和开通时建技能用的 schema。
  分拣 run 还在用的写库函数挪到 `core/sortdb.py`。`[sort] engine` 开关去掉，只有新路。
- 旧的先计划后执行：`core/work.py`、`core/executor.py`、`core/gate_hook.py`，`/api/runs/*`、`/api/items/<id>/prepare|session`，
  命令行 `work / runs / prepare / approve / tidy / distill`（新加 `dream`），页面上的「看计划 / 照这个办 / 开会话办 / 看记录」和两个弹框。
  `executor.child_env` 挪到 `llm.child_env`。
- `inbox.auto_go`（程序按等级替本人开办）：开不开办由分拣 run 决定（`new_task(start=true)`）。
- launchd 的 `pull`、`report` 两个任务：`serve` 一个进程全包（`pipeline.Puller` 每 2 分钟拉一轮，08:30 后第一轮出日报）。
  新用户开通只生成 `serve` 的 plist。本人的两个旧 plist 已停用，挪到 `users/alice/launchd/retired/`，要退回就挪回
  `~/Library/LaunchAgents/` 再 `launchctl bootstrap`。

## 留着的、为什么
- `items` 表照旧（页面的「事情」「回话」列表都读它，当视图用）；换成 tasks + 进度文件是数据迁移，行为上没有收益，等页面要改时一起做。
- 办理闸门（`talk_hook`、`grants`、`look`）：硬边界，见第 3 阶段说明。
- `autoreply` 的保险（开关、只限内部、认得出人、30 分钟、一人一天一次、一小时 20 条、发前补拉一次）：程序把关，判断在分拣 run。

## 验证
- 全量测试 772 个通过（删了测旧分拣、旧执行、旧沉淀的；自动回复的保险改成走分拣 run 重写了）。
- 真实消息：黄崇山 16:03 来消息 → 分拣 run 拟了草稿 → 本人 16:04 自己回了 → 草稿自动关掉。
- 页面浅色、深色、窄屏回归，控制台没报错。
