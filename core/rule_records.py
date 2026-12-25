"""逐条规则的执行记录。自动发信直接读 auto_log，后续投递状态的变化也同步可见。"""
from contextlib import closing

FIELDS = {
    "new_task": ("title", "action"),
    "attach": ("title", "why"),
    "close_task": ("why",),
    "waiting": ("who", "what", "due"),
    "notify": ("text",),
    "no_reply": ("why",),
}


def logs(con, rule_id):
    if not rule_id:
        return []
    rows = con.execute("""
        select at, status, name, text, item_id from (
            select at, status, name, text, item_id, id, 1 as sent from auto_log where rule_id=?
            union all
            select at, status, name, text, item_id, id, 0 as sent from rule_events where rule_id=?
        ) order by at desc, sent desc, id desc limit 50""", (rule_id, rule_id))
    return [dict(row) for row in rows]


def record(con, rule_id, status, name, text, item_id, now):
    con.execute("insert into rule_events(rule_id,status,name,text,item_id,at) values(?,?,?,?,?,?)",
                (rule_id, status, name, text, item_id, now))


def _details(tool, args, result, x):
    outcome = result["content"][0]["text"]
    item_id = str(args.get("task") or "").strip() if tool in ("attach", "close_task") else ""
    if tool == "new_task" and x.created:
        # 同一轮可能并行建几件事，以这一次工具返回的编号为准。
        item_id = next((tid for tid in x.created if tid in outcome), x.created[0] if len(x.created) == 1 else "")
    fields = [str(args[k]).strip() for k in FIELDS[tool] if args.get(k)]
    note = " · ".join(fields)[:500]
    return item_id, "\n".join(s for s in (note, outcome) if s)


def tracked(tools, x, db, resolve, log):
    """只记录有确切规则编号、成功执行的动作。记录失败不影响已完成的动作。"""
    def wrap(tool, fn, desc, schema):
        def run(args):
            result = fn(args)
            if result.get("is_error"):
                return result
            try:
                rule_id = resolve(args.get("rule"))
                if rule_id:
                    item_id, text = _details(tool, args, result, x)
                    status = "ignored" if tool == "no_reply" else tool
                    with closing(db()) as con:
                        record(con, rule_id, status, x.title, text, item_id, x.now)
                        con.commit()
            except Exception as exc:  # noqa: BLE001 已办完，不能因记账失败请模型再办一次
                log(f"规则执行记录写入失败（{tool}）：{type(exc).__name__}")
            return result

        rule = {"type": "string", "description": "这一步依据的本人规则编号，无匹配规则时留空"}
        return run, desc, {**schema, "properties": {**schema["properties"], "rule": rule}}

    return {k: wrap(k, *v) if k in FIELDS else v for k, v in tools.items()}


def bind_task(con, item_id, x, ref):
    """自动开办前绑定来信会话，不能通过办理工具绕过「不自动回复」。"""
    from . import store
    if x.channel != "internal_direct" or not x.rules.items:
        return
    key = x.rules.resolve(ref)
    stamp = x.rules.grants.get(key, "")
    binding = f"{key}:{stamp}"
    store.meta_set(con, f"rule-reply:{item_id}:{x.title}", binding)
    if store.get_item(con, item_id)["conv"] == x.conv:
        store.meta_set(con, f"rule-reply:{item_id}:", binding)


def reply_hold(con, cfg, item_id, to):
    """办理前、重试前复核这条规则。其他收件人仍按已有办事权限判断。"""
    from . import rules, store
    binding = store.meta_get(con, f"rule-reply:{item_id}:{to}", "")
    if not binding:
        return ""
    key, _, stamp = binding.partition(":")
    if stamp and rules.snapshot(cfg).grants.get(key) == stamp:
        return ""
    return "规则未允许自动回复或已更改，发回原会话需要你确认"
