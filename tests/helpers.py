"""Builders for synthetic collector snapshots."""
import copy
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from sysbot import service  # noqa: E402
from sysbot.config import DEFAULTS, HostConfig  # noqa: E402

logging.disable(logging.CRITICAL)


# Tests must never touch the real user systemd or crontab (a live bot may be installed on this machine).
def _blocked(*a, **k):
    raise AssertionError("test tried to touch the real system: %r" % (a,))


service.systemctl = _blocked
service._crontab_get = _blocked
service._crontab_set = _blocked
service._run = _blocked

GiB = 2**30
CLK = 100
BOOT = 1_700_000_000


def host(name="h1", **opts):
    return HostConfig(name=name, target="local", opts=dict(DEFAULTS, **opts))


def proc(pid, comm="python3", ppid=1, user="alice", cpu_ticks=0, start=0, rss=100 * 2**20, cmd=None,
         cgroup="/user.slice/user-1000.slice/session-3.scope", state="S", tty=None, cwd=None):
    return {"pid": pid, "ppid": ppid, "state": state, "comm": comm, "user": user, "tty": tty,
            "cpu_ticks": cpu_ticks, "threads": 1, "start_ticks": start, "rss": rss,
            "cmd": cmd or comm, "cgroup": cgroup, "cwd": cwd}


def gpu(index=0, mem_used=1 * GiB, mem_total=80 * GiB, util=0.0, temp=40.0, procs=(), throttle="0x0"):
    return {"index": index, "uuid": "GPU-%d" % index, "name": "NVIDIA TestGPU", "util": util, "mem_util": 0.0,
            "mem_used": float(mem_used), "mem_total": float(mem_total), "temp": temp, "power": 100.0,
            "power_limit": 300.0, "fan": None, "throttle": throttle,
            "procs": [{"pid": p, "mem": float(m), "name": "python3"} for p, m in procs]}


def raw(ts=BOOT + 10_000, procs=None, gpus=None, mem_total=64 * GiB, mem_avail=48 * GiB, cpu_total=0, cpu_idle=0,
        disks=None, oom_kill=0, logins=None, boot_time=BOOT, docker=None, gpu_error=None, swap=(0, 0),
        cores=None, fields=None):
    return {
        "ts": ts, "host": "testhost", "clk_tck": CLK, "ncpu": 8, "collector_v": 3, "kernel": "6.0",
        "uptime": ts - boot_time, "boot_time": boot_time, "load": [1.0, 1.0, 1.0],
        "cpu": {"total": cpu_total, "idle": cpu_idle, "cores": cores or {}, "fields": fields,
                "freq": {}, "temp": None, "model": None},
        "mem": {"MemTotal": mem_total, "MemAvailable": mem_avail, "SwapTotal": swap[0], "SwapFree": swap[1],
                "Cached": 0, "Dirty": 0},
        "oom_kill": oom_kill,
        "disks": disks if disks is not None else [
            {"mount": "/", "dev": "/dev/sda1", "fs": "ext4", "total": 1000 * GiB, "used": 500 * GiB,
             "free": 500 * GiB, "inodes_pct": 10.0}],
        "gpus": gpus if gpus is not None else [], "gpu_error": gpu_error,
        "docker": docker or {}, "logins": logins or [],
        "procs": copy.deepcopy(procs if procs is not None else [proc(100, "bash", cmd="-bash")]),
        "collect_secs": 0.1,
    }


def disk(mount="/", total_gib=1000, free_gib=500, inodes_pct=10.0):
    return {"mount": mount, "dev": "/dev/x", "fs": "ext4", "total": total_gib * GiB,
            "used": (total_gib - free_gib) * GiB, "free": free_gib * GiB, "inodes_pct": inodes_pct}


class Recorder:
    """notify() sink that records (level, text) pairs."""

    def __init__(self):
        self.msgs = []

    def __call__(self, level, text):
        self.msgs.append((level, text))

    def levels(self):
        return [lv for lv, _ in self.msgs]

    def text(self):
        return "\n".join(t for _, t in self.msgs)

    def clear(self):
        self.msgs.clear()
