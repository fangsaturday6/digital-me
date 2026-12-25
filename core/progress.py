"""每件事的进度文件（docs/ALWAYS-ON.md 6.2、7）：记忆目录下 progress/<事情编号>.md。

办理时智能体调 progress 工具写（状态、一句话结果、做完了、还剩、坑、下一步；外部的东西写指针），
下一次 run 开头带上它，这件事接着从这里办；每夜整理时补齐今天办过却没写进度的。
这件事办没办完以进度文件为准，正常结束后 done 归到「办完」，dropped 归到「不办」。"""
import re
import time

FIELDS = (("done_list", "做完了"), ("left", "还剩"), ("pitfalls", "坑"), ("next", "下一步"))
MAX = 2000


def path(cfg, item_id):
    return cfg.memory_dir / "progress" / f"{re.sub(r'[^0-9A-Za-z_-]', '_', str(item_id))}.md"


def write(cfg, item, status, result, **more):
    """覆盖写这件事的进度。more 里是 FIELDS 的几项。返回文件路径。"""
    label = {"done": "办完了", "dropped": "不办了", "doing": "在办"}[status]
    lines = ["---", f"item: {item['id']}", f"title: {' '.join(str(item['title'] or '').split())[:60]}",
             f"status: {status}", f"updated: {time.strftime('%Y-%m-%d %H:%M')}", "---",
             f"## 状态\n{label}：{result}"]
    for k, name in FIELDS:
        v = str(more.get(k) or "").strip()
        if v:
            lines.append(f"## {name}\n{v[:MAX]}")
    p = path(cfg, item["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(p)
    return p


def read(cfg, item_id):
    try:
        return path(cfg, item_id).read_text(encoding="utf-8")
    except OSError:
        return ""


def block(cfg, item_id):
    """run 开头带上的那段；没有就空串。"""
    text = read(cfg, item_id).strip()
    return f"## 这件事的进度（{path(cfg, item_id)}，你上次写的）\n{text}\n\n" if text else ""


def missing(con, cfg, since):
    """今天办过、却没写进度（或进度比最后一次办理还旧）的事：[(编号, 标题)]。"""
    out = []
    for r in con.execute("select t.item_id, max(t.updated_at) at, i.title from talks t left join items i on i.id=t.item_id "
                         "where t.updated_at>=? group by t.item_id", (since,)):
        p = path(cfg, r["item_id"])
        if not p.exists() or p.stat().st_mtime < (r["at"] or 0) - 60:
            out.append((r["item_id"], r["title"] or ""))
    return out
