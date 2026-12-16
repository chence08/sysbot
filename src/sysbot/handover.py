"""Move the running bot to another host from Telegram (`/handover HOST`).

The other host needs a standby copy: sysbot installed with a config that uses the same bot token, but
no service running. The handover runs these steps:

  1. preflight: over SSH, `sysbot handover-check` on the target reports its version, a hash of its token,
     its hosts, whether a copy already runs there, and whether it can reach Telegram;
  2. the running bot stops polling Telegram, so the two copies never compete for messages;
  3. `sysbot handover-receive` on the target takes this bot's state (so restart notices and reboot
     detection carry on), installs the service and guardian there, and waits until the bot is up;
  4. only then does this copy remove its own service and guardian and exit, becoming the standby.

If any step fails before 4, the running bot carries on where it was.

`/handover` pushes: the running bot must be able to SSH to the target. Where the network only allows the
other direction (the target can reach the bot's host but not vice versa), run `sysbot takeover` on the
target instead. It pulls: `sysbot handover-release` stops the running copy and returns its state, then
the target starts its own service with that state. If the local start fails, the bot is sent back.
"""
import hashlib
import json
import os
import shlex
import subprocess
import time

from . import __version__, service

# How a target runs sysbot when its host block has no `sysbot_cmd`: `sysbot` on PATH (pip install),
# else the git checkout in ~/.local/share/sysbot that the README suggests.
AUTO_CMD = ('if command -v sysbot >/dev/null 2>&1; then exec sysbot "$@"; '
            'elif [ -d "$HOME/.local/share/sysbot/src" ]; then cd "$HOME/.local/share/sysbot" && '
            'PYTHONPATH=src exec python3 -m sysbot "$@"; '
            'else echo "sysbot is not installed (not on PATH, no ~/.local/share/sysbot)" >&2; exit 127; fi')
NOT_INSTALLED = 127


def token_hash(token):
    """Enough to tell whether two configs share a token, without revealing it."""
    return hashlib.sha256((token or "").encode()).hexdigest()[:16]


def remote_argv(host, *args):
    script = host["sysbot_cmd"] + ' "$@"' if host["sysbot_cmd"] else AUTO_CMD
    inner = "sh -c %s sysbot %s" % (shlex.quote(script), " ".join(shlex.quote(a) for a in args))
    return (["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"] + list(host["ssh_args"])
            + [host.target, inner])


def run_remote(host, *args, data=None, timeout=60):
    """Run `sysbot ARGS` on the host. Returns (returncode, stdout, stderr)."""
    try:
        p = subprocess.run(remote_argv(host, *args), input=data, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "timed out after %ds" % timeout
    except OSError as e:
        return -1, "", str(e)


def last_json(text):
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                pass
    return None


def preflight(host, cfg, here, run=run_remote):
    """Check that `host` can take over. Returns (ok, lines) where lines explain each finding."""
    if host.local:
        return False, ["The bot already runs on %s." % host.name]
    rc, out, err = run(host, "handover-check", timeout=60)
    if rc == 255:
        return False, ["Could not SSH to %s: %s" % (host.name, ((err or "").strip().splitlines() or ["?"])[-1][:200]),
                       "If %s can reach %s but not the other way round, run `sysbot takeover` on %s instead."
                       % (host.name, here, host.name)]
    if rc == NOT_INSTALLED:
        return False, ["sysbot is not installed on %s. Install a standby there: clone the repo to "
                       "~/.local/share/sysbot and copy this bot's config (same token) to "
                       "~/.config/sysbot/config.toml. Or set sysbot_cmd for the host." % host.name]
    info = last_json(out)
    if info is None:
        msg = (err or out).strip().splitlines()[-1:] or ["no output"]
        if "invalid choice" in (err or ""):
            msg = ["its sysbot is older than 1.2 and cannot take a handover; update it (git pull)"]
        return False, ["Could not check %s (exit %s): %s" % (host.name, rc, msg[0][:300])]
    if info.get("error"):
        return False, ["%s: %s" % (host.name, info["error"])]
    ok, lines = True, ["%s runs sysbot %s, config %s." % (host.name, info.get("version", "?"), info.get("config"))]
    checks = [
        (info.get("token_sha") == token_hash(cfg.token), "same bot token",
         "its config has a different bot token, so it would be a different bot"),
        (not info.get("service_active"), "no copy running there",
         "a sysbot service is already running there; two copies would compete"),
        (info.get("telegram") == "ok", "Telegram reachable", "it cannot reach Telegram: %s" % info.get("telegram")),
    ]
    passed = [good for ok_, good, _ in checks if ok_]
    if passed:
        text = ", ".join(passed)
        lines.append("✓ " + text[0].upper() + text[1:] + ".")
    for ok_, _, bad in checks:
        if not ok_:
            ok = False
            lines.append("✗ " + bad[0].upper() + bad[1:] + ".")
    if sorted(info.get("chat_ids") or []) != sorted(cfg.chat_ids):
        lines.append("⚠ Its chat_ids differ: %s" % ", ".join(map(str, info.get("chat_ids") or [])))
    theirs = set(info.get("hosts") or [])
    mine = {h.name for h in cfg.hosts}
    if theirs != mine:
        if mine - theirs:
            lines.append("⚠ It would stop watching: %s" % ", ".join(sorted(mine - theirs)))
        if theirs - mine:
            lines.append("⚠ It would also watch: %s" % ", ".join(sorted(theirs - mine)))
    if here not in theirs:
        lines.append("⚠ %s is not in its config, so this machine would no longer be monitored." % here)
    return ok, lines


# ---------------------------------------------------------------- target side (run over SSH)
def check_info(cfg, telegram_probe=None):
    """What `sysbot handover-check` prints, as a dict."""
    from .telegram import TgConn

    try:
        if telegram_probe is None:
            TgConn(cfg.token, connect_timeout=8).call("getMe", {}, attempts=3)
        else:
            telegram_probe(cfg.token)
        tg = "ok"
    except Exception as e:
        tg = "%s: %s" % (type(e).__name__, str(e)[:200])
    active = service.systemctl("is-active", service.UNIT_NAME).stdout.strip() in ("active", "activating")
    return {"version": __version__, "config": str(cfg.path), "token_sha": token_hash(cfg.token),
            "chat_ids": cfg.chat_ids, "hosts": [h.name for h in cfg.hosts], "service_active": active,
            "telegram": tg}


def receive(cfg, state, data, install=service.install, uninstall=service.uninstall, wait=30):
    """`sysbot handover-receive`: adopt the sender's state, then install and start the service.
    Returns the dict to print."""
    log = []
    try:
        req = json.loads(data)
        prev = req["state"]
        if not isinstance(prev.get("alive"), (int, float)):
            raise ValueError("state has no 'alive' time")
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        return {"ok": False, "error": "bad handover request: %s" % e}
    state.ensure()
    tmp = state.state.with_name("state.handover.tmp")
    tmp.write_text(json.dumps(prev))
    tmp.replace(state.state)
    state.exit.write_text("%d handover %s %s\n" % (time.time(), _word(req.get("from")), _word(req.get("to"))))
    if install(cfg.path, guardian=True, start=True, out=log.append) != 0:
        uninstall(out=log.append)
        return {"ok": False, "error": "install failed", "log": log}
    deadline = time.time() + wait
    while time.time() < deadline:
        if service.systemctl("is-active", service.UNIT_NAME).stdout.strip() == "active":
            return {"ok": True, "log": log}
        time.sleep(1)
    uninstall(out=log.append)
    return {"ok": False, "error": "the service did not become active", "log": log}


def _word(s):
    return "".join(c for c in str(s or "?") if not c.isspace()) or "?"


def local_name(cfg):
    import socket

    local = [h.name for h in cfg.hosts if h.local]
    return local[0] if local else socket.gethostname().split(".")[0]


def release(cfg, state, caller_hash, to, uninstall=service.uninstall, wait=20):
    """`sysbot handover-release`: stop the running bot here quietly and return its state."""
    if caller_hash != token_hash(cfg.token):
        return {"ok": False, "error": "the bot here uses a different token"}
    if service.systemctl("is-active", service.UNIT_NAME).stdout.strip() not in ("active", "activating"):
        return {"ok": False, "error": "no sysbot service is running here"}
    state.ensure()
    state.handing_over.write_text(_word(to))
    log = []
    try:
        uninstall(out=log.append)          # stops the bot; it sees the marker and exits without a goodbye
    finally:
        state.handing_over.unlink(missing_ok=True)
    prev = state.read()
    if not prev:
        return {"ok": False, "error": "stopped, but found no state to hand over", "log": log}
    prev["alive"] = time.time()
    return {"ok": True, "from": local_name(cfg), "state": prev, "log": log}


def takeover(cfg, state, from_name=None, run=run_remote, out=print, receive_fn=None):
    """`sysbot takeover [HOST]`: pull the bot to this machine from the host that runs it. Returns 0 on success."""
    receive_fn = receive_fn or receive
    here = local_name(cfg)
    if service.systemctl("is-active", service.UNIT_NAME).stdout.strip() in ("active", "activating"):
        out("The bot already runs here (%s)." % here)
        return 1
    if from_name:
        h = cfg.host(from_name)
        if h is None or h.local:
            out("%r is not a remote host in this config." % from_name)
            return 1
        candidates = [h]
    else:
        candidates = [h for h in cfg.hosts if not h.local]
    source, mine = None, token_hash(cfg.token)
    for h in candidates:
        rc, o, e = run(h, "handover-check", timeout=60)
        info = last_json(o) or {}
        if info.get("service_active") and info.get("token_sha") == mine:
            source = h
            break
        out("%s: %s" % (h.name, "not running this bot" if info else
                        "could not check (exit %s): %s" % (rc, ((e or o).strip().splitlines() or ["?"])[-1][:200])))
    if source is None:
        out("Found no host running this bot that this machine can reach.")
        return 1
    out("The bot runs on %s; taking it over to %s..." % (source.name, here))
    rc, o, e = run(source, "handover-release", mine, here, timeout=90)
    res = last_json(o) or {}
    if not res.get("ok"):
        out("%s would not release the bot: %s" % (source.name, res.get("error") or (e or o).strip()[-300:]))
        return 1
    req = json.dumps({"from": source.name, "to": here, "state": res["state"]})
    got = receive_fn(cfg, state, req)
    if got.get("ok"):
        out("Done: the bot runs on %s. %s is now a standby." % (here, source.name))
        return 0
    out("Starting here failed (%s); sending the bot back to %s." % (got.get("error"), source.name))
    back = json.dumps({"from": here, "to": source.name, "state": res["state"]})
    rc, o, e = run(source, "handover-receive", data=back, timeout=240)
    ok = (last_json(o) or {}).get("ok")
    out("The bot is back on %s." % source.name if ok else
        "Could not restart it on %s either: run `sysbot install-service` there." % source.name)
    return 1


# ---------------------------------------------------------------- sender side teardown
def is_service_main_pid(pid=None):
    """True only if this process is the main process of sysbot.service. (INVOCATION_ID is not enough: it is
    inherited by everything started from a systemd-managed session.)"""
    pid = os.getpid() if pid is None else pid
    r = service.systemctl("show", "-p", "MainPID", "--value", service.UNIT_NAME)
    return r.returncode == 0 and r.stdout.strip() == str(pid)


def retire_here(under_systemd):
    """Remove this host's service and guardian without stopping the running process, so it can say
    goodbye first. Returns True if systemd should then be asked to stop the service."""
    if not under_systemd:
        return False
    service.uninstall(out=lambda m: None, stop=False)
    return True
