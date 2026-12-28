"""Per-host collection: run the collector (locally or over SSH) on a schedule and feed the monitor."""
import collections
import json
import logging
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

from .lifecycle import beat
from .monitor import Monitor
from .snapshot import Snapshot

log = logging.getLogger("sysbot.host")
COLLECTOR = Path(__file__).with_name("collector.py")
KILLER = Path(__file__).with_name("killer.py")


class CollectError(RuntimeError):
    pass


class SudoError(CollectError):
    pass


class Collector:
    """Runs collector.py on a host: `ssh HOST python3 -` with the script on stdin (nothing is installed
    remotely), or directly for target "local". SSH connections are multiplexed and kept alive."""

    def __init__(self, host):
        self.host = host
        self.script = COLLECTOR.read_bytes()
        args = [] if host["redact_cmdlines"] else ["--no-redact"]
        if host.local:
            self.prefix, self.python = [], [sys.executable, "-"]
        else:
            cdir = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / ("sysbot-ssh-%d" % os.getuid())
            cdir.mkdir(mode=0o700, exist_ok=True)
            self.prefix = (["ssh", "-C", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                         "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
                         "-o", "ControlMaster=auto", "-o", "ControlPath=%s/%%C" % cdir,
                         "-o", "ControlPersist=10m"]
                        + list(host["ssh_args"]) + [host.target])
            self.python = [host["python"], "-"]
        self.cmd = self.prefix + self.python + args

    def collect(self):
        try:
            p = subprocess.run(self.cmd, input=self.script, capture_output=True, timeout=self.host["ssh_timeout"])
        except subprocess.TimeoutExpired:
            raise CollectError("timed out after %ss" % self.host["ssh_timeout"]) from None
        if p.returncode != 0:
            err = p.stderr.decode(errors="replace").strip()
            raise CollectError("exit %d: %s" % (p.returncode, err[-400:] or "(no output)"))
        try:
            return json.loads(p.stdout)
        except ValueError:
            raise CollectError("collector printed invalid JSON: %r" % p.stdout[:200]) from None


    def kill(self, targets, sig, wait=10, owner=None):
        """Signal [(pid, start_ticks), ...] on the host. Returns {pid: outcome}; see killer.py.
        `owner`: act as this account through sudo, for processes the bot's own account may not signal."""
        req = json.dumps({"targets": targets, "signal": sig, "wait": wait})
        sudo = ["sudo", "-n", "-u", "#" + owner if owner.isdigit() else owner] if owner else []
        cmd = sudo + self.python + [req]
        if not self.host.local:   # ssh hands the command to a remote shell
            cmd = self.prefix + sudo[:3] + [shlex.quote(a) for a in sudo[3:]] + self.python + [shlex.quote(req)]
        p = subprocess.run(cmd, input=KILLER.read_bytes(), capture_output=True, timeout=wait + 30)
        if p.returncode != 0:
            err = p.stderr.decode(errors="replace").strip()[-300:]
            if owner and "sudo:" in err:   # sudo refused, so nothing was signalled
                raise SudoError(err)
            raise CollectError("exit %d: %s" % (p.returncode, err))
        return {int(k): v for k, v in json.loads(p.stdout)["results"].items()}


class HostWorker:
    """Owns one host: its collector, latest snapshot and alert monitor, polled on its own thread."""

    def __init__(self, host, notify, on_snapshot=None, collector=None):
        self.host = host
        self.name = host.name
        self.collector = collector or Collector(host)
        self.monitor = Monitor(host.name, host, notify)
        self.on_snapshot = on_snapshot
        self.lock = threading.Lock()
        self.snap = None
        self.last_error = None
        self.first_done = threading.Event()
        self.cpu_hist = collections.deque(maxlen=30)   # (ts, total CPU %) for the /cpu sparkline

    @property
    def heartbeat(self):
        return "host:" + self.name

    @property
    def stale_after(self):
        return self.host["poll_secs"] + self.host["ssh_timeout"] + 60

    def poll_once(self):
        try:
            raw = self.collector.collect()
        except Exception as e:
            self.last_error = "%s: %s" % (type(e).__name__, e)
            log.warning("[%s] collect failed: %s", self.name, self.last_error)
            with self.lock:
                self.monitor.failed(self.last_error)
            self.first_done.set()
            return
        with self.lock:
            snap = Snapshot(raw, self.snap, label=self.name)
            self.snap = snap
            self.last_error = None
            if snap.cpu_pct is not None:
                self.cpu_hist.append((snap.ts, snap.cpu_pct))
            try:
                self.monitor.update(snap)
            except Exception:
                log.exception("[%s] monitor failed", self.name)
        self.first_done.set()
        if self.on_snapshot:
            self.on_snapshot(self)

    def loop(self, skip_first=False):
        while True:
            beat(self.heartbeat)
            t0 = time.time()
            if not skip_first:
                self.poll_once()
            skip_first = False
            time.sleep(max(1.0, self.host["poll_secs"] - (time.time() - t0)))
