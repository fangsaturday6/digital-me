"""每个人一个工作目录 users/<名字>/：config.toml、profile.md、cards/、data/。框架代码里不写任何人的信息。"""
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEYS = Path.home() / ".config" / "me"      # 每个人的 Key、网站账号；测试里换成临时目录
SHARED = ROOT / "shared"     # 团队共用的东西（shared/cards）；测试里换成临时目录
KNOWN = {"me", "at_me", "port", "allow_auto", "sources", "creds_files", "data_dir", "memory_dir", "wecom", "mask", "guest"}


@dataclass
class Config:
    user: str
    me: str
    home: Path
    data_dir: Path
    at_me: tuple = ()
    port: int = 8766
    allow_auto: bool = False
    sources: list = field(default_factory=list)
    creds_files: list = field(default_factory=list)
    wecom: dict = field(default_factory=dict)
    mask_extra: list = field(default_factory=list)
    memory_path: Path | None = None    # config.toml 的 memory_dir；不写就用 home/memory
    guest: bool = False                # 借住在别人电脑上：不能用这台电脑主人的登录态（settings.LOCAL）
    config_sources: list = None        # config.toml 里写的来源；sources 是按开关算过的
    extra: dict = field(default_factory=dict)   # 其余顶层表，比如 [meetings] [buyer]，由各连接器自己读

    def __post_init__(self):
        if self.config_sources is None:
            self.config_sources = list(self.sources)

    @property
    def memory_dir(self):
        return self.memory_path or self.home / "memory"

    @property
    def db_path(self):
        return self.data_dir / "me.db"

    @property
    def cards_dir(self):
        return self.home / "cards"

    @property
    def profile_path(self):
        return self.home / "profile.md"

    def profile(self):
        p = self.profile_path
        return p.read_text(encoding="utf-8") if p.exists() else f"姓名：{self.me}"


def load(user, root=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", user or ""):
        raise ValueError(f"非法用户名：{user!r}")
    home = Path(ROOT if root is None else root) / "users" / user   # 运行时取 ROOT，测试里能换
    raw = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    data = Path(raw.get("data_dir", "data")).expanduser()
    if not data.is_absolute():
        data = home / data
    mem = None
    if raw.get("memory_dir"):
        mem = Path(raw["memory_dir"]).expanduser()
        if not mem.is_absolute():
            mem = home / mem
    cfg = Config(
        user=user, me=raw["me"], home=home, data_dir=data,
        at_me=tuple(raw.get("at_me", [])), port=int(raw.get("port", 8766)),
        allow_auto=bool(raw.get("allow_auto", False)), sources=list(raw.get("sources", [])),
        creds_files=list(raw.get("creds_files", [])), wecom=dict(raw.get("wecom", {})),
        mask_extra=list(raw.get("mask", {}).get("extra", [])), memory_path=mem,
        extra={k: v for k, v in raw.items() if k not in KNOWN and isinstance(v, dict)}, guest=raw.get("guest") is True)
    from . import settings      # settings 要用 Config，放这里免得循环引用
    s = settings.load(cfg)
    cfg.sources = settings.sources(cfg, s)
    qw = str(s["verified"].get("qw") or "")
    if qw:
        cfg.wecom["me_ids"] = sorted({*cfg.wecom.get("me_ids", []), qw})
    return cfg


ENV_RE = re.compile(r"""^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$""")


def _env_value(v):
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    return re.sub(r"\s+#.*$", "", v).strip()


def read_env(path):
    out = {}
    p = Path(path).expanduser()
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            m = ENV_RE.match(line)
            if m:
                out[m.group(1)] = _env_value(m.group(2))
    return out


def creds(cfg):
    """按 creds_files 的顺序合并，后面的覆盖前面的。工作目录里只写路径，不写密钥本身。"""
    env = {}
    own = KEYS / f"{cfg.user}.env"      # 页面上填的都存这里（account.key_file）
    for f in [*cfg.creds_files, own]:
        env.update(read_env(f))
    return env
