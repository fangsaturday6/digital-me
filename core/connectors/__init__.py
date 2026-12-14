"""连接器注册表。新来源在这里登记一行，再在 users/<人>/config.toml 的 sources 里启用。"""
from .buyer import Buyer
from .mail import Mail
from .meetings import Meetings
from .wecom import Wecom

REGISTRY = {"wecom": Wecom, "mail": Mail, "meetings": Meetings, "buyer": Buyer}
# 不参与沉淀的来源：记忆生成的跟进，加上声明了 distill = False 的连接器
NO_DISTILL_SOURCES = ("memory",) + tuple(sorted(n for n, c in REGISTRY.items() if not c.distill))


def no_distill_sql(col="source"):
    """拼进 where 的条件：排除不参与沉淀的来源。来源名只来自本文件的常量，不是外部输入。"""
    return f"coalesce({col},'') not in ({','.join(repr(s) for s in NO_DISTILL_SOURCES)})"


def off_sql(cfg, col="source"):
    """拼进 where 的条件：排除登记过、但这个人没启用的来源（停用的来源，它的事项不显示、不计数、不去办）。
    记忆生成的跟进（memory）等不在注册表里的来源不受影响。来源名只来自注册表，不是外部输入。"""
    off = sorted(set(REGISTRY) - set(cfg.sources))
    return f"coalesce({col},'') not in ({','.join(repr(s) for s in off)})" if off else "1=1"


def app_of(source):
    """来源 → 本人在哪个程序里看和回（企微、邮箱）。不在注册表里的算企微。"""
    return getattr(REGISTRY.get(source), "app", "企微")


def build(cfg, **kw):
    out = {}
    for name in cfg.sources:
        if name not in REGISTRY:
            raise ValueError(f"不认识的来源：{name}")
        out[name] = REGISTRY[name](cfg, **kw)
    return out
