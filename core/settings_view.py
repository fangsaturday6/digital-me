"""设置弹框的全部状态，一次读完（GET /api/settings）。分类名和页面左栏一致；每一项和它自己的接口返回的一样。"""
from . import account, autoreply, engine, mail_settings, outlook_auth, perms, rules, schedules, settings, sites
from .connectors import wecom_external


def auto_view(con, cfg):
    s = settings.load(cfg)
    return {"auto": s["auto"], "why": s["auto_why"],
            "external": wecom_external.enabled(cfg), "list": autoreply.to_json(con)}


def bad(cfg):
    """哪几类没接好、要本人去处理：页面在这几类和「设置」上亮红点。每次拉状态都会算，只读本地文件。"""
    s, a, out = settings.load(cfg), account.to_json(cfg), []
    if not (a["bff"]["has"] and a["was"]["has"]) or cfg.guest and not (a["bff"]["ok"] and a["was"]["ok"]):
        out.append("account")
    if s["setup"] == "engine":
        out.append("engine")
    if any(x["error"] for x in sites.to_json(cfg)["list"]):
        out.append("sites")
    if s["auto"] == "off" and s["auto_why"]:
        out.append("rules")
    return out


def grants(cfg, cards):
    """同意过的动作；分类是技能的，显示技能的名字（旧数据迁过来时只记了英文名）。"""
    return [{**g, "kind_label": cards[g["kind"][5:]].title or g["kind_label"]}
            if g["kind"].startswith("card:") and g["kind"][5:] in cards else g for g in perms.all_json(cfg)]


def to_json(con, cfg, cards, mail=False):
    s = settings.to_json(cfg)
    return {**s, "bad": bad(cfg), "sections": {
        "account": {**account.to_json(cfg), "mail": mail_settings.to_json(cfg) if mail else None,
                    "outlook": outlook_auth.status(cfg) if mail and not cfg.guest else None},
        "engine": engine.to_json(cfg), "sites": sites.to_json(cfg), "rules": rules.to_json(cfg, con),
        "perms": {"caps": s["caps"], "grants": grants(cfg, cards)},
        "schedules": schedules.to_json(con, cfg)}}
