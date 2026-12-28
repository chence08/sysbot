"""Configuration: one Telegram bot, any number of hosts.

    [telegram]
    token = "123456:ABC..."
    chat_ids = [123456789]

    [defaults]            # thresholds/options applied to every host
    poll_secs = 15

    [[host]]
    name = "gpu-1"        # label used in alerts and commands
    ssh = "gpu-1"         # ~/.ssh/config alias, user@host, or "local"

    [[host]]
    ssh = "local"
    ram_avail_warn_pct = 15   # per-host override of any [defaults] key

The flat single-host format of sysbot 0.x (telegram_token / chat_ids / ssh_host plus thresholds at
the top level) is still accepted.
"""
import difflib
import os
import re
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# Per-host options. Every key can be set in [defaults] or in a [[host]] table.
DEFAULTS = {
    # --- collection
    "poll_secs": 15,
    "ssh_timeout": 40,              # seconds for one collection (ssh + collector)
    "ssh_args": [],                 # extra ssh arguments, e.g. ["-p", "2222"]
    "python": "python3",            # interpreter on the host (needs Python 3.7+)
    "sysbot_cmd": "",               # how /handover runs sysbot there; "" = `sysbot` on PATH or ~/.local/share/sysbot
    "redact_cmdlines": True,        # mask tokens/passwords in command lines before they leave the host
    "allow_kill": False,            # let /kill end processes here (only those the bot's account may signal)
    "unreachable_after": 3,         # consecutive failed polls before alerting
    # --- new / heavy processes
    "new_proc_min_age": 20,         # ignore processes younger than this (s)
    "heavy_cpu_pct": 50.0,          # a process is "heavy" at >= this CPU% ...
    "heavy_rss_gib": 2.0,           # ... or this much RSS, or any GPU memory
    "new_proc_ignore": r"^(sshd|sshd-session|bash|zsh|sh|sudo|tmux.*|screen|cron|nvidia-smi|ps|top|htop|btop|nvtop)$",
    "repeat_cooldown_secs": 1800,   # same command signature announced again only after this
    "proc_rss_growth_gib": 8.0,     # per-process RSS growth within growth_window_secs -> leak alert
    "growth_window_secs": 300,
    # --- memory
    "ram_avail_warn_pct": 10.0,
    "ram_avail_crit_pct": 5.0,
    "ram_jump_gib": 32.0,           # host RAM use rises this much within growth_window_secs
    "swap_warn_pct": 25.0,
    # --- cpu
    "cpu_warn_pct": 95.0,
    "cpu_warn_polls": 4,
    "load_warn_per_cpu": 1.5,
    # --- gpu
    "vram_jump_gib": 8.0,           # GPU memory rises this much within growth_window_secs
    "vram_warn_pct": 95.0,
    "gpu_temp_warn": 85.0,
    "gpu_temp_crit": 92.0,
    "gpu_busy_pct": 50.0,           # GPU busy/idle transitions (info)
    "gpu_busy_polls": 2,
    "gpu_busy_alerts": True,
    # --- disk
    "disk_warn_pct": 90.0,
    "disk_crit_pct": 95.0,
    "disk_fill_gib": 50.0,          # free space drops this much within disk_fill_window_secs
    "disk_fill_window_secs": 600,
    "inode_warn_pct": 90.0,
    # --- process table
    "zombie_warn": 20,
    "dstate_warn": 10,
    "proc_spike": 500,              # process count jump in a single poll
    # --- noise control
    "info_alerts": True,            # logins, containers, GPU jobs, new workloads
    "container_alerts": True,       # container start/stop (grouped per poll)
    "max_listed": 8,
}

LOCAL_TARGETS = ("local", "localhost")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
LEGACY_GLOBAL = {"telegram_token", "chat_ids", "ssh_host", "state_dir"}


class ConfigError(ValueError):
    pass


@dataclass
class HostConfig:
    name: str
    target: str                     # ssh destination, or "local"
    opts: dict = field(default_factory=dict)

    @property
    def local(self):
        return self.target in LOCAL_TARGETS

    def __getitem__(self, key):    # monitor/render code reads options like a dict
        return self.opts[key]


@dataclass
class Config:
    token: str
    chat_ids: list
    hosts: list
    state_dir: Path
    path: Path | None = None

    def host(self, name):
        for h in self.hosts:
            if h.name.lower() == name.lower():
                return h
        return None


def default_state_dir():
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(base) / "sysbot"


def find_config(explicit=None):
    """Explicit path, then $SYSBOT_CONFIG, ./config.toml, ~/.config/sysbot/config.toml."""
    if explicit:
        return Path(explicit).expanduser()
    if os.environ.get("SYSBOT_CONFIG"):
        return Path(os.environ["SYSBOT_CONFIG"]).expanduser()
    for p in (Path("config.toml"), Path.home() / ".config" / "sysbot" / "config.toml"):
        if p.exists():
            return p
    return Path.home() / ".config" / "sysbot" / "config.toml"


def _check_opts(where, opts):
    for k, v in opts.items():
        if k not in DEFAULTS:
            hint = difflib.get_close_matches(k, DEFAULTS, n=1)
            raise ConfigError("%s: unknown option %r%s" % (where, k, " (did you mean %r?)" % hint[0] if hint else ""))
        want = DEFAULTS[k]
        ok = (isinstance(v, bool) if isinstance(want, bool) else
              isinstance(v, (int, float)) and not isinstance(v, bool) if isinstance(want, float) else
              isinstance(v, int) and not isinstance(v, bool) if isinstance(want, int) else
              isinstance(v, list) and all(isinstance(x, str) for x in v) if isinstance(want, list) else
              isinstance(v, type(want)))
        if not ok:
            raise ConfigError("%s: %s must be %s, got %r" % (where, k, type(want).__name__, v))
    if "new_proc_ignore" in opts:
        try:
            re.compile(opts["new_proc_ignore"])
        except re.error as e:
            raise ConfigError("%s: new_proc_ignore is not a valid regex: %s" % (where, e)) from None


def _chat_ids(v):
    if isinstance(v, (int, str)):
        v = [v]
    try:
        return [int(x) for x in v if str(x).strip()]
    except (TypeError, ValueError):
        raise ConfigError("chat_ids must be a list of integers") from None


def parse(data, path=None, env=None):
    """Build a Config from a parsed TOML dict (plus environment overrides)."""
    env = os.environ if env is None else env
    data = dict(data)
    legacy = "host" not in data and ("ssh_host" in data or "telegram_token" in data)

    if legacy:
        tg = {"token": data.pop("telegram_token", ""), "chat_ids": data.pop("chat_ids", [])}
        target = data.pop("ssh_host", "local")
        state_dir = data.pop("state_dir", None)
        defaults = data
        host_tables = [{"ssh": target}]
    else:
        tg = data.pop("telegram", {})
        defaults = data.pop("defaults", {})
        host_tables = data.pop("host", [])
        state_dir = data.pop("state_dir", None)
        if data:
            raise ConfigError("unknown top-level key(s): %s (expected [telegram], [defaults], [[host]], state_dir)"
                              % ", ".join(sorted(data)))
        unknown_tg = set(tg) - {"token", "chat_ids"}
        if unknown_tg:
            raise ConfigError("[telegram]: unknown key(s) %s" % ", ".join(sorted(unknown_tg)))
    if not isinstance(host_tables, list):
        raise ConfigError("hosts must be given as [[host]] tables")

    _check_opts("[defaults]", defaults)
    base = dict(DEFAULTS, **defaults)

    hosts, seen = [], set()
    for i, t in enumerate(host_tables, 1):
        t = dict(t)
        target = str(t.pop("ssh", "") or "").strip()
        if not target:
            raise ConfigError("[[host]] #%d: 'ssh' is required (an ssh alias, user@host, or \"local\")" % i)
        name = str(t.pop("name", "") or "").strip()
        if not name:
            name = socket.gethostname().split(".")[0] if target in LOCAL_TARGETS else target.split("@")[-1]
        if not NAME_RE.match(name):
            raise ConfigError("[[host]] #%d: name %r must be 1-32 chars of letters, digits, '.', '_' or '-'"
                              % (i, name))
        if name.lower() in seen:
            raise ConfigError("duplicate host name %r" % name)
        seen.add(name.lower())
        _check_opts("[[host]] %s" % name, t)
        hosts.append(HostConfig(name=name, target=target, opts=dict(base, **t)))
    if not hosts:
        raise ConfigError("no hosts configured: add at least one [[host]] table")

    token = env.get("SYSBOT_TELEGRAM_TOKEN") or env.get("TELEGRAM_TOKEN") or tg.get("token", "")
    chats = env.get("SYSBOT_CHAT_IDS") or env.get("TELEGRAM_CHAT_ID")
    chat_ids = _chat_ids(chats.split(",") if chats else tg.get("chat_ids", []))
    sd = env.get("SYSBOT_STATE_DIR") or state_dir
    return Config(token=str(token).strip(), chat_ids=chat_ids, hosts=hosts,
                  state_dir=Path(sd).expanduser() if sd else default_state_dir(),
                  path=Path(path).resolve() if path else None)


def load(path):
    path = Path(path)
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError("config file not found: %s (copy config.example.toml)" % path) from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError("%s: %s" % (path, e)) from None
    return parse(data, path)
