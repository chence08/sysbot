#!/usr/bin/env python3
"""sysbot collector: one read-only JSON snapshot of a Linux host.

This file is self-contained on purpose. The bot pipes it to ``ssh HOST python3 -``
(or runs it locally), so it must only use the standard library and stay compatible
with Python 3.7+, which is what older servers tend to have.

Everything that needs history (CPU %, deltas, "new" detection) is computed by the
bot; the collector only reports what it sees right now.

Usage: python3 collector.py [--no-redact]
"""
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import time

COLLECTOR_VERSION = 2
PAGE = os.sysconf("SC_PAGE_SIZE")
CLK = os.sysconf("SC_CLK_TCK")
REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "nfs", "nfs4", "cifs", "vfat",
           "ceph", "lustre", "gpfs", "fuse.sshfs"}
SKIP_MOUNT_PREFIXES = ("/snap", "/var/lib/docker", "/var/lib/containers", "/run", "/proc", "/sys")

# Command lines are shown in chat messages, so mask the usual ways secrets end up in argv.
# A flag or variable is secret when its name *ends* in one of these (so --tokenizer-path is left alone).
_KEYWORDS = (r"(?:token|secret|passw(?:or)?d|passwd|pass|credentials?|"
             r"(?:api|access|secret|private|auth|license)[_-]?key|apikey)")
_FLAG_RE = re.compile(r"(?i)(--?(?:[\w.]*[-_.])?" + _KEYWORDS + r"|--auth)(=|\s+)(?!-)(\S+)")
_KV_RE = re.compile(r"(?i)(\b(?:[\w.]*[-_.])?" + _KEYWORDS + r"=)(\S+)")
_URL_RE = re.compile(r"(://[^/\s:@]+:)[^@\s/]+@")


def redact(cmd):
    cmd = _URL_RE.sub(r"\1***@", cmd)
    cmd = _FLAG_RE.sub(lambda m: m.group(1) + m.group(2) + "***", cmd)
    return _KV_RE.sub(lambda m: m.group(1) + "***", cmd)


def read(path, default=""):
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return default


def run(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, "", str(e)


_users = {}


def username(uid):
    if uid not in _users:
        try:
            _users[uid] = pwd.getpwuid(uid).pw_name
        except KeyError:
            _users[uid] = str(uid)
    return _users[uid]


def tty_name(tty_nr):
    if not tty_nr:
        return None
    major = (tty_nr >> 8) & 0xFFF
    minor = (tty_nr & 0xFF) | ((tty_nr >> 12) & 0xFFF00)
    if 136 <= major <= 143:
        return "pts/%d" % ((major - 136) * 256 + minor)
    if major == 4:
        return "tty%d" % minor
    return "%d:%d" % (major, minor)


def procs(do_redact):
    out = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        stat = read("/proc/%d/stat" % pid)
        if not stat:
            continue
        try:
            lp, rp = stat.index("("), stat.rindex(")")
            comm = stat[lp + 1:rp]
            f = stat[rp + 2:].split()
            # f[0]=state f[1]=ppid f[4]=tty_nr f[11]=utime f[12]=stime f[17]=threads f[19]=starttime f[21]=rss
            st = os.stat("/proc/%d" % pid)
        except (ValueError, OSError):
            continue
        cmd = read("/proc/%d/cmdline" % pid).replace("\x00", " ").replace("\n", " ⏎ ").strip()
        if do_redact:
            cmd = redact(cmd)
        cg = read("/proc/%d/cgroup" % pid).strip().splitlines()
        cg = cg[-1].split(":", 2)[-1] if cg else ""
        try:
            cwd = os.readlink("/proc/%d/cwd" % pid)
        except OSError:
            cwd = None
        out.append({
            "pid": pid,
            "ppid": int(f[1]),
            "state": f[0],
            "comm": comm,
            "user": username(st.st_uid),
            "tty": tty_name(int(f[4])),
            "cpu_ticks": int(f[11]) + int(f[12]),
            "threads": int(f[17]),
            "start_ticks": int(f[19]),
            "rss": int(f[21]) * PAGE,
            "cmd": (cmd or "[%s]" % comm)[:400],
            "cgroup": cg,
            "cwd": cwd,
        })
    return out


def meminfo():
    m = {}
    for line in read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        parts = v.split()
        if parts:
            m[k] = int(parts[0]) * 1024
    if "MemAvailable" not in m:  # very old kernels
        m["MemAvailable"] = m.get("MemFree", 0) + m.get("Cached", 0) + m.get("Buffers", 0)
    return {k: m.get(k, 0) for k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree", "Cached", "Dirty")}


def cpu_total():
    vals = [int(x) for x in read("/proc/stat").splitlines()[0].split()[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return {"total": sum(vals[:8]), "idle": idle}


def disks():
    seen, out = set(), []
    for line in read("/proc/mounts").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        dev, mnt, fs = parts[:3]
        mnt = mnt.replace("\\040", " ")
        if fs not in REAL_FS or dev in seen or mnt.startswith(SKIP_MOUNT_PREFIXES):
            continue
        seen.add(dev)
        try:
            s = os.statvfs(mnt)
        except OSError:
            continue
        total = s.f_blocks * s.f_frsize
        if total == 0:
            continue
        out.append({"mount": mnt, "dev": dev, "fs": fs, "total": total, "free": s.f_bavail * s.f_frsize,
                    "used": (s.f_blocks - s.f_bfree) * s.f_frsize,
                    "inodes_pct": 100.0 * (s.f_files - s.f_ffree) / s.f_files if s.f_files else 0.0})
    return out


def num(x):
    try:
        return float(x.strip())
    except ValueError:
        return None


def gpus():
    """Returns (gpus, error). No nvidia-smi on PATH means "no NVIDIA GPUs": ([], None)."""
    if not shutil.which("nvidia-smi"):
        return [], None
    fields = ("index,uuid,name,utilization.gpu,utilization.memory,memory.used,memory.total,"
              "temperature.gpu,power.draw,power.limit,fan.speed,clocks_throttle_reasons.active")
    rc, out, err = run(["nvidia-smi", "--query-gpu=" + fields, "--format=csv,noheader,nounits"])
    if rc != 0:
        return [], (err or out).strip()[:300] or "nvidia-smi exited with status %d" % rc
    res = []
    for line in out.strip().splitlines():
        c = [x.strip() for x in line.split(",")]
        if len(c) < 12:
            continue
        res.append({"index": int(c[0]), "uuid": c[1], "name": c[2], "util": num(c[3]), "mem_util": num(c[4]),
                    "mem_used": (num(c[5]) or 0) * 2**20, "mem_total": (num(c[6]) or 0) * 2**20,
                    "temp": num(c[7]), "power": num(c[8]), "power_limit": num(c[9]), "fan": num(c[10]),
                    "throttle": c[11], "procs": []})
    by_uuid = {g["uuid"]: g for g in res}
    rc, out, _ = run(["nvidia-smi", "--query-compute-apps=pid,gpu_uuid,used_memory,process_name",
                      "--format=csv,noheader,nounits"])
    if rc == 0:
        for line in out.strip().splitlines():
            c = [x.strip() for x in line.split(",", 3)]
            if len(c) == 4 and c[1] in by_uuid and c[0].isdigit():
                by_uuid[c[1]]["procs"].append({"pid": int(c[0]), "mem": (num(c[2]) or 0) * 2**20, "name": c[3]})
    return res, None


def docker_names():
    """Container id -> name/image. Empty when docker is missing or the user lacks socket access."""
    if not shutil.which("docker"):
        return {}
    rc, out, _ = run(["docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}\t{{.Image}}"], timeout=8)
    if rc != 0:
        return {}
    res = {}
    for line in out.strip().splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            res[parts[0]] = {"name": parts[1], "image": parts[2]}
    return res


def logins():
    rc, out, _ = run(["who"], timeout=5)
    res = []
    for line in out.strip().splitlines():
        p = line.split()
        if len(p) >= 2:
            src = line[line.rfind("(") + 1:line.rfind(")")] if "(" in line else ""
            res.append({"user": p[0], "tty": p[1], "since": " ".join(p[2:4]), "from": src})
    return res


def collect(do_redact=True):
    t0 = time.time()
    snap = {"ts": t0, "host": socket.gethostname(), "clk_tck": CLK, "ncpu": os.cpu_count(),
            "collector_v": COLLECTOR_VERSION, "kernel": os.uname().release}
    snap["uptime"] = float(read("/proc/uptime").split()[0])
    snap["boot_time"] = round(t0 - snap["uptime"])
    snap["load"] = [float(x) for x in read("/proc/loadavg").split()[:3]]
    snap["cpu"] = cpu_total()
    snap["mem"] = meminfo()
    vm = dict(line.split() for line in read("/proc/vmstat").splitlines() if line.count(" ") == 1)
    snap["oom_kill"] = int(vm.get("oom_kill", 0))
    snap["disks"] = disks()
    snap["gpus"], snap["gpu_error"] = gpus()
    snap["docker"] = docker_names()
    snap["logins"] = logins()
    snap["self_pids"] = [os.getpid(), os.getppid()]
    snap["procs"] = [p for p in procs(do_redact) if p["pid"] not in snap["self_pids"]]
    snap["collect_secs"] = round(time.time() - t0, 2)
    return snap


def main():
    if not os.path.isdir("/proc/self"):
        sys.stderr.write("sysbot collector: /proc not found; only Linux hosts are supported\n")
        sys.exit(2)
    print(json.dumps(collect(do_redact="--no-redact" not in sys.argv), separators=(",", ":")))


if __name__ == "__main__":
    main()
