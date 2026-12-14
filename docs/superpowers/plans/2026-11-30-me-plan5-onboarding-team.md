# me 计划 5：给第二个人用——冷启动、团队卡、合规闸门 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 新同事用几条命令就能开通：
- 建工作目录；
- 读他过去 30 天的企微消息，生成个人档案草稿、草稿卡，并匹配团队卡；
- 他在页面上逐条过一遍提议，然后正式开跑；
- 跑熟的卡可以发布到团队，发布前自动脱敏，本人确认后才发布；
- 开通第二个人之前，必须先有合规的书面确认。

**Architecture:**
- 团队卡放在仓库根目录的 `shared/cards/`。
- 加载做法卡时，个人卡优先；个人没有、团队有的卡，标记为 `team=True`，等级强制为 0。
- 对团队卡做任何写操作（升级、加规则）之前，先把它复制成个人卡（`adopt`），这样不会改到团队里那一份。
- 冷启动分两步：
  - `observe`：按 6 小时一个窗口，倒着拉 30 天的会话存档，只入库，不分拣；
  - `bootstrap`：用模型从"别人问 → 本人答"的对话里，生成档案草稿和建卡提议。建卡提议复用计划 2 的 proposals 表。

**Tech Stack:** Python 3.11 标准库、pytest。

**设计依据：** DESIGN.md 的 Q10、Q11、Q12、Q15。

**前置条件：** 计划 2、3、4 都已经合入。

---

## 默认取值

| 项 | 取值 |
|---|---|
| 合规闸门 | 仓库根目录要有 `COMPLIANCE.md`，里面有一行 `确认日期: YYYY-MM-DD`；没有这个文件时，`init` 只允许建第一个用户 |
| 新用户端口 | 已有用户里最大的端口号 + 1，从 8766 开始算 |
| 历史窗口 | 每次拉 6 小时，从现在往前拉 30 天；支持断点续拉（meta `observe:until`）；每个窗口之间停 1 秒 |
| 档案草稿 | 写到 `users/<人>/profile.draft.md`，不覆盖 `profile.md`；页面提示"档案草稿已生成，请本人确认后改名" |
| 草稿卡 | 只在"本人回复 ≥3 次"的同一类活上提议，写进 proposals 表（kind=card），在页面上逐条接受 |
| 匹配团队卡 | 模型判断历史里有和团队卡同类的活时，提议 kind=inherit；接受后把团队卡复制成个人卡，等级 0 |
| 发布脱敏 | 正文先 mask；再把出现在本人记忆"人"里的名字、对话里出现过的名字都换成"某同事"；"例子"那一节只保留前 3 条 |
| 发布流程 | `publish-card` 不带 `--yes` 时只打印脱敏后的全文；带上 `--yes` 才写入 `shared/cards/<name>.md`；如果团队里已有同名卡，必须再加 `--replace` |

## 文件结构

```
core/templates/config.toml    新：新用户配置模板（占位符 {me} {port}）
core/templates/profile.md     新：档案模板
core/templates/launchd.plist  新：plist 模板（占位符 {label} {user} {cmd} {root} {interval_or_keepalive}）
core/onboard.py               新：init、observe、bootstrap
core/team.py                  新：load_team、adopt、desensitize、publish
core/cards.py                 改：Card 加 team: bool = False；新增 load_for(cfg) = 个人卡 + 团队卡
core/connectors/wecom.py      改：新增 pull_range(con, begin, end, log)，拉一个指定窗口
core/proposals.py             改：accept 支持 kind=inherit；rule/upgrade 作用在团队卡上时先 adopt
core/actions.py               改：set_card_level 遇到团队卡先 adopt
core/__main__.py、core/web.py、core/pipeline.py 改：凡是加载卡的地方都改成 cards.load_for(cfg)；新增命令 init / observe / bootstrap / publish-card
core/webui/index.html         改：做法卡弹框里团队卡加"团队"标签；inherit 提议的渲染
tests/test_onboard.py test_team.py（新），test_cards/test_proposals/test_actions/test_wecom 追加
```

约定和计划 3、4 相同。本计划不在真实数据上运行 observe 和 bootstrap，那一步由控制者在本人同意后执行。

---

### Task 1: 团队卡的加载和 adopt

**接口：**
- `cards.load_for(cfg) -> (cards, errors)`：
  - 先用 `load_all_safe(cfg.cards_dir)` 读个人卡；
  - 如果 `cfg.extra.get("team", {}).get("enabled", True)` 为真，再用 `load_all_safe(ROOT/"shared"/"cards")` 读团队卡，个人卡里没有的才并进来，并且设 `team=True`、`level=0`；
  - 团队目录的路径通过 `config.ROOT` 拿到，测试时用 monkeypatch 换成 tmp 目录。
- `team.adopt(cfg, card) -> Card`：
  - 把团队卡文件复制到 `cfg.cards_dir/<name>.md`，frontmatter 里 level 改成 0，并加一行 `from_team: <name>`；
  - 走 `cards._locked` 和 `_replace`；
  - 个人目录里已有同名文件时，直接返回解析出来的个人卡，不覆盖；
  - 返回个人卡，`team=False`。
- `actions.set_card_level`、`proposals.accept`（rule/upgrade）：卡是 team 时先 `adopt`，之后对返回的个人卡操作。
- 把所有调用 `load_all_safe(cfg.cards_dir)` 加载卡的地方，换成 `cards.load_for(cfg)`：`__main__` 的 pull、web.App.cards_and_errors、distill 命令。

**测试（要点）：**
- 团队卡只在个人没有的时候出现，等级被强制为 0，`team` 为 True；
- 团队卡升级后：个人目录里多出这张卡，等级 1；团队那份文件原封不动；
- 对团队卡接受一条规则提议后：规则只写进个人卡；
- `adopt` 遇到个人已有同名卡时不覆盖。

- [ ] 先写测试，确认失败；再实现，确认通过；commit："feat: 团队卡：个人优先，改动前先复制成个人卡"

---

### Task 2: 发布到团队（脱敏 + 本人确认）

**接口：**
- `team.desensitize(cfg, card) -> str`：
  - 对全文执行 `mask(text, cfg.mask_extra)`；
  - 收集名字：本人记忆里 type=person 的 `meta.key`，加上库里 messages 的 sender、receiver（最多取 500 个，长度 2–4 个字）；
  - 正文里出现这些名字的，都换成"某同事"，本人名字（`cfg.me`）同样替换；
  - "例子"那一节只保留前 3 行；
  - frontmatter 里 level 改为 0，删掉 `from_team` 行。
- `team.publish(cfg, name, yes=False, replace=False) -> dict`：
  - 卡不存在时返回 `{"ok": False, "error": "没有这张卡"}`；
  - `yes` 为 False 时返回 `{"ok": True, "preview": 文本}`；
  - `yes` 为 True 时：团队里已有同名卡、并且 `replace` 为 False，返回 `{"ok": False, "error": "团队里已有同名卡，要覆盖加 --replace"}`；否则在加锁的前提下写入 `shared/cards/<name>.md`，返回 `{"ok": True, "path": 相对路径}`。
- 命令行：`publish-card <name> [--yes] [--replace]`。

**测试（要点）：**
- 预览里：手机号已被打码；记忆里的人名、对话里出现的人名都被替换成"某同事"；"例子"只剩 3 行；level 为 0；
- 不带 `yes` 时不写文件；
- 已有同名卡时需要 `replace` 才写。

- [ ] 先写测试，确认失败；再实现，确认通过；commit："feat: 做法卡发布到团队：自动脱敏，先预览后确认"

---

### Task 3: init 和合规闸门

**接口：**
- `onboard.init(root, user, me, at_me=(), creds_files=()) -> dict`：
  - user 必须匹配 `[A-Za-z0-9_-]+`；`users/<user>` 已存在时返回错误；
  - **合规闸门**：`users/` 下已有其他用户，而 `root/COMPLIANCE.md` 不存在，或者里面没有 `确认日期: \d{4}-\d{2}-\d{2}` 这一行，就返回 `{"ok": False, "error": "推广给第二个人之前，需要合规书面确认：把确认日期写进 COMPLIANCE.md"}`；
  - 用模板生成 `config.toml`：sources 为 wecom，`allow_auto = false`，端口按"已有最大端口 + 1"，`creds_files` 用传入的值，wecom 节从模板里拿；
  - 生成 `profile.md`，以及 `cards/` 和 `memory/` 两个目录；
  - 生成 `launchd/` 下的 pull 和 serve 两个 plist，Label 为 `com.<user>.me.pull` 和 `com.<user>.me.serve`；
  - 返回 `{"ok": True, "port": n, "home": 相对路径}`。
- 命令行 `init`：用法为 `python -m core --user <新用户> init --me 姓名 [--at @姓名 ...] [--creds 路径 ...]`。argparse 需要允许 init 时 `users/<user>` 不存在，也就是 init 分支不调用 `config.load`。

**测试（要点）：**
- tmp 根目录下第一个用户能建成功，端口 8766，目录齐全，plist 能被 `plistlib` 解析；
- 建第二个用户时，没有 COMPLIANCE.md 会被拒绝；写入确认日期后可以建成功，端口 8767；
- 非法用户名、重复建同一个用户都会被拒绝。

- [ ] 先写测试，确认失败；再实现，确认通过；commit："feat: 新用户开通命令和合规闸门"

---

### Task 4: observe——分窗口拉 30 天历史

**接口：**
- `Wecom.pull_range(con, begin, end, log) -> list[str]`：
  - 对每个 op 拉一次 `[begin, end]`，入库时 `processed` 直接写 1；可以给 `store.insert_message` 加一个可选参数 `processed=0`；
  - 不更新游标，失败的 op 返回错误列表。
- `onboard.observe(cfg, conns, days=30, window=6*3600, now=None, sleep=time.sleep, log=print) -> dict`：
  - 从 meta `observe:until` 开始继续，没有就从 now 开始；每次往前推一个窗口，直到 `now - days*86400` 为止；
  - 每个窗口结束后写入 `observe:until` 并提交；
  - 每个窗口之间调用 `sleep(1)`；
  - 只对实现了 `pull_range` 的连接器生效；
  - 返回 `{"windows": n, "errors": [...]}`；出错的窗口记下来，不中断整个过程。
- 命令行：`observe [--days 30]`。运行时和拉取共用 `pull.lock`。

**测试（要点）：**
- 假 http 记录每次请求的起止时间，断言窗口首尾相接、没有缺口，一共 `days*4` 个窗口；
- 中途抛异常后再跑一次，从断点继续，前面的窗口不重拉；
- 入库的消息 `processed` 为 1，不会进入分拣。

- [ ] 先写测试，确认失败；再实现，确认通过；commit："feat: 冷启动分窗口回拉历史，只入库不分拣，可断点续拉"

---

### Task 5: bootstrap——档案草稿、草稿卡、匹配团队卡

**接口：**
- `onboard.pairs(con, cfg, limit=120) -> list[dict]`：
  - 找出本人发出的文字消息，以及同一会话里紧挨在它前面的一条对方消息，组成 `{q, a, who, conv, t}`；
  - 内容都要 mask；
  - 按时间倒序，最多取 limit 对。
- `onboard.bootstrap(con, cfg, llm, now, log) -> dict`：
  - **第一次调用模型**：根据最多 120 对 pairs，生成档案草稿。schema 为 `{"duty": str, "style": [str], "redlines": [str]}`，写成 `users/<人>/profile.draft.md`，格式和 profile 模板一致；
  - **第二次调用模型**：把 pairs 归类。schema 同计划 2 的 `CARD_SCHEMA`，但 item_ids 换成 pair 的序号（字符串形式）；
    - 每类至少 3 对，名字要合法，不能和现有卡重名；
    - 每类写入 `proposals.add(kind="card", ...)`；body 和计划 2 一样，examples 用"问：…／答：…"，`item_ids` 为空列表，因为历史消息没有对应的待办；
  - **第三次调用模型**：只在有团队卡时调用。给出团队卡的 name、title，以及"什么情况算"这一节，让模型挑出历史里出现过的团队卡，每张写一条 `proposals.add(kind="inherit", card=name, title=f"用团队的「{title}」卡", body={"name": name}, key=name)`；
  - 每次调用模型之前都要先 commit，模型失败只记日志；
  - 返回 `{"profile": bool, "cards": n, "inherit": m}`。
- `proposals.accept` 支持 kind=inherit：调用 `team.adopt`；团队卡已经不存在时，返回"团队里已经没有这张卡了"。
- 页面：inherit 提议显示为"团队卡"标签，标题用 title，按钮文字是"不要"和"用这张卡"。如果 `profile.draft.md` 存在，顶部显示一行提示"档案草稿已生成，确认后把 profile.draft.md 改名为 profile.md"。这个状态通过 `/api/state` 增加的 `profile_draft: bool` 字段传给页面，页面上不显示路径以外的技术信息。
- 命令行 `bootstrap`。

**测试（要点）：**
- 假的 llm 依次返回三种结果，断言：生成了 profile.draft.md；有 1 条 card 提议，它的 examples 里包含"问："；有 1 条 inherit 提议；
- 接受 inherit 提议后，个人目录里出现这张卡，等级 0；
- pairs 的内容已经打码。

- [ ] 先写测试，确认失败；再实现，确认通过；commit："feat: 冷启动生成档案草稿、草稿卡和团队卡匹配"

---

### Task 6: 回归和文档（控制者自己做）

- [ ] 在 README 里写清楚新人开通的流程。README 放在仓库根目录，最多 40 行，只写命令和每一步要做的确认：
  - 第一步：管理员确认 COMPLIANCE.md 存在；
  - 第二步：`init`；
  - 第三步：本人运行 `claude` 登录，并配好凭据文件；
  - 第四步：`observe`；
  - 第五步：`bootstrap`；
  - 第六步：打开页面，逐条过提议，确认档案草稿；
  - 第七步：本人同意后，安装 launchd。
- [ ] 在自己（alice）的环境里跑一遍全量测试，然后重启服务做回归：团队卡目录为空时，所有行为都和之前一样。
- [ ] 本计划**不**在真实环境里开通第二个人。合规确认属于本人和公司的事，不由我来做。

## Self-Review

- Q10：个人卡和团队卡两层，发布要脱敏并由本人确认，继承过来的卡等级从 0 开始。见 Task 1、2、5。
- Q11：冷启动只观察不动手，读 30 天历史，生成草稿卡、匹配团队卡，在页面上逐条过。见 Task 4、5。
- Q12：档案草稿从历史中自动生成，由本人修改确认。见 Task 5。
- Q15：发布时自动脱敏并由本人确认；推广之前有合规闸门；各用户的数据目录分开存放。见 Task 2、3。
