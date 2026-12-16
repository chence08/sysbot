"""Liveness and lifecycle: heartbeats, systemd notify/watchdog, single-instance lock, and the
records that let the bot explain on restart how its previous run ended."""
import fcntl
import json
import logging
import os
import socket
import threading
import time
import traceback
from pathlib import Path

from .fmt import dur, esc, short

log = logging.getLogger("sysbot")

# ---------------------------------------------------------------------------------------- heartbeats

HEARTBEATS = {}
LAST_WORDS = [None]   # callable(level, html) that sends synchronously; set by Bot.run()


def beat(name):
    HEARTBEATS[name] = time.time()


def sd_notify(msg):
    """Minimal sd_notify(3). No-op unless started by systemd with Type=notify."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
        return True
    except OSError as e:
        log.warning("sd_notify failed: %s", e)
        return False


def guarded(name, fn):
    """Thread target wrapper: if a worker thread dies, say so and exit the whole process so the
    service manager restarts it, instead of leaving a half-alive bot."""
    def run():
        err = "returned"
        try:
            fn()
        except BaseException as e:
            traceback.print_exc()
            err = "%s: %s" % (type(e).__name__, e)
        log.critical("thread %s exited unexpectedly (%s); exiting for restart", name, err)
        if LAST_WORDS[0]:
            LAST_WORDS[0]("crit", "💥 <b>sysbot crashing</b>: thread %s died (%s). Restarting in ~10s." % (
                esc(name), esc(short(err, 300))))
        os._exit(1)
    return run


def stale(limits, now=None):
    now = time.time() if now is None else now
    return [n for n, lim in limits.items() if now - HEARTBEATS.get(n, 0) > lim]


def watchdog_loop(limits_fn, interval=10):
    """Ping the systemd watchdog only while every loop has made progress recently. If one hangs,
    pings stop and systemd (WatchdogSec=) kills and restarts the service."""
    reported = set()
    while True:
        bad = stale(limits_fn())
        if not bad:
            sd_notify("WATCHDOG=1")
            reported.clear()
        elif set(bad) - reported:
            log.error("watchdog: no progress from %s; letting systemd restart us", ", ".join(bad))
            reported.update(bad)
        time.sleep(interval)


# ---------------------------------------------------------------------------------------- state files

class State:
    """Files in the state directory (default ~/.local/state/sysbot)."""

    def __init__(self, state_dir):
        self.dir = Path(state_dir)
        self.state = self.dir / "state.json"      # last-alive time + each host's boot time
        self.exit = self.dir / "last_exit"        # "<ts> <result> <code> <status>" from ExecStopPost
        self.lock = self.dir / "sysbot.lock"
        self.pause = self.dir / "PAUSE"           # present = stopped on purpose; guardian leaves it alone
        self.guardian_log = self.dir / "guardian.log"
        self.bot_log = self.dir / "bot.log"
        self.handing_over = self.dir / "handing-over"   # present while `handover-release` stops the bot
        self._lockf = None
        self._write_lock = threading.Lock()

    def ensure(self):
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def acquire_lock(self):
        """Exclusive lock for the lifetime of the process. False if another instance holds it."""
        self.ensure()
        f = open(self.lock, "w")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        f.write(str(os.getpid()))
        f.flush()
        self._lockf = f
        return True

    def release_lock(self):
        if self._lockf is not None:
            self._lockf.close()
            self._lockf = None

    def read(self):
        try:
            return json.loads(self.state.read_text())
        except (OSError, ValueError):
            return None

    def write(self, hosts_boot):
        """Atomically replace state.json. Called from several host threads, so serialize writers and
        give each its own temp file."""
        with self._write_lock:
            tmp = self.state.with_name("state.%d.%d.tmp" % (os.getpid(), threading.get_ident()))
            try:
                self.ensure()
                tmp.write_text(json.dumps({"alive": time.time(), "pid": os.getpid(), "hosts": hosts_boot}))
                tmp.replace(self.state)
            except OSError as e:
                log.warning("could not write %s: %s", self.state, e)
                tmp.unlink(missing_ok=True)

    def record_exit(self, env=None):
        """Called from the unit's ExecStopPost; systemd passes the outcome in the environment."""
        env = os.environ if env is None else env
        self.ensure()
        self.exit.write_text("%d %s %s %s\n" % (time.time(), env.get("SERVICE_RESULT", "unknown"),
                                                env.get("EXIT_CODE", "-"), env.get("EXIT_STATUS", "-")))

    def take_exit(self):
        """Read and consume the last exit record."""
        try:
            parts = self.exit.read_text().split()
            self.exit.write_text("")
            return {"ts": float(parts[0]), "result": parts[1],
                    "code": parts[2] if len(parts) > 2 else "-", "status": parts[3] if len(parts) > 3 else "-"}
        except (OSError, ValueError, IndexError):
            return None


EXIT_REASONS = {
    "signal": "was killed by signal %(status)s",
    "watchdog": "hung and was killed by the watchdog",
    "exit-code": "crashed (exit status %(status)s)",
    "oom-kill": "was killed by the OOM killer",
    "core-dump": "crashed with a core dump (signal %(status)s)",
    "timeout": "timed out while starting or stopping",
    "success": "was stopped cleanly",
}


def comeback_message(prev_state, exit_rec, boots, unreachable, hosts_desc, now=None):
    """Startup notice. Explains how the previous run ended, how long the bot was offline, and which
    hosts rebooted meanwhile. `boots` maps host name -> current boot time (hosts that answered).
    Returns (level, html)."""
    now = time.time() if now is None else now
    level, lines = "info", []
    if not prev_state:
        lines.append("🟢 <b>sysbot started</b>, watching %s. /help" % hosts_desc)
    else:
        down = dur(now - prev_state["alive"])
        last = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(prev_state["alive"]))
        if exit_rec and exit_rec["result"] == "handover":
            lines.append("🔀 <b>sysbot moved</b> from <b>%s</b> to <b>%s</b> (offline %s). Watching %s." % (
                esc(exit_rec["code"]), esc(exit_rec["status"]), down, hosts_desc))
        else:
            if exit_rec and exit_rec["ts"] >= prev_state["alive"] - 60:
                why = EXIT_REASONS.get(exit_rec["result"], "stopped (%(result)s)") % exit_rec
                level = "info" if exit_rec["result"] == "success" else "warn"
            else:
                why = "ended without leaving a reason (killed outside systemd, or power loss)"
                level = "warn"
            lines.append("♻️ <b>sysbot back</b>: previous run %s. Offline %s (last alive %s). Watching %s." % (
                esc(why), down, last, hosts_desc))
        old_boots = prev_state.get("hosts") or {}
        for name, bt in sorted(boots.items()):
            if name in old_boots and abs(bt - old_boots[name]) > 120:
                level = "crit"
                lines.append("🔄 <b>[%s]</b> rebooted while the bot was offline (booted %s)." % (
                    esc(name), time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(bt))))
    for name in unreachable:
        level = "crit" if prev_state else "warn"
        lines.append("🔴 <b>[%s]</b> is not answering yet." % esc(name))
    return level, "\n".join(lines)
