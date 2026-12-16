"""Turn snapshots into Telegram HTML messages."""
import collections
import time

from .fmt import GiB, bar, dur, esc, fine_bar, gib, level, short, spark

THROTTLE_BITS = {0x1: "idle", 0x2: "app-clocks", 0x4: "sw-power-cap", 0x8: "HW-SLOWDOWN", 0x10: "sync-boost",
                 0x20: "SW-THERMAL", 0x40: "HW-THERMAL", 0x80: "HW-POWER-BRAKE", 0x100: "display-clocks"}
BAD_THROTTLE = 0x8 | 0x20 | 0x40 | 0x80


def throttle_int(t):
    try:
        return int(t, 16)
    except (TypeError, ValueError):
        return 0


def throttle_text(t):
    v = throttle_int(t)
    names = [n for b, n in THROTTLE_BITS.items() if v & b]
    return ",".join(names) if names else "none"


def header(snap, extra=""):
    name = "<b>%s</b>" % esc(snap.label)
    if snap.host != snap.label:
        name += " (%s)" % esc(snap.host)
    return name + (" · " + extra if extra else "")


def gpu_short(name):
    return short(name.replace("NVIDIA ", "").replace("GeForce ", ""), 18)


def proc_line(snap, p, origin=True):
    gpu = " 🎮%s:%s" % (",".join(map(str, p["gpus"])), gib(p["vram"])) if p["vram"] else ""
    head = "%-7d %-9s %5.0f%% %6s%s  %s" % (p["pid"], short(p["user"], 9), p["cpu"], gib(p["rss"]), gpu,
                                           dur(p["age"]))
    lines = [head, "  " + short(p["cmd"], 110)]
    if origin:
        lines.append("  ↳ " + snap.origin(p["pid"])[1])
    return "\n".join(lines)


def _disk_pct(d):
    tot = d["used"] + d["free"]
    return 100.0 * d["used"] / tot if tot else 0.0


def render_status(snap, active_alerts=""):
    r = snap.raw
    m = r["mem"]
    out = [header(snap, "up %s · %s ago" % (dur(r["uptime"]), dur(time.time() - snap.ts)))]
    pre = []
    cpu = snap.cpu_pct
    pre.append("CPU  %s %5s  load %.1f/%.1f/%.1f (%d cpu)" % (
        bar(cpu), "%.0f%%" % cpu if cpu is not None else "?", *r["load"], r["ncpu"]))
    ids = _core_order(snap)
    for i in range(0, min(len(ids), 96), 32):
        pre.append("%s %s" % ("Cores" if i == 0 else "     ", "".join(level(snap.core_pct[x]) for x in ids[i:i + 32])))
    mu = 100 - snap.mem_avail_pct
    pre.append("RAM  %s %4.0f%%  %s/%s" % (bar(mu), mu, gib(snap.mem_used), gib(m["MemTotal"])))
    if m["SwapTotal"]:
        su = m["SwapTotal"] - m["SwapFree"]
        pre.append("Swap %s %4.0f%%  %s/%s" % (bar(100 * su / m["SwapTotal"]), 100 * su / m["SwapTotal"],
                                                gib(su), gib(m["SwapTotal"])))
    for d in r["disks"]:
        pct = _disk_pct(d)
        pre.append("Disk %s %4.0f%%  %s free  %s" % (bar(pct), pct, gib(d["free"]), d["mount"]))
    if r.get("gpu_error"):
        pre.append("GPU  ERROR: " + r["gpu_error"])
    for g in snap.gpus:
        pre.append("GPU%d %s %4.0f%%  %s/%s VRAM  %.0f°C %.0fW  %s" % (
            g["index"], bar(g["util"]), g["util"] or 0, gib(g["mem_used"]), gib(g["mem_total"], 0),
            g["temp"] or 0, g["power"] or 0, gpu_short(g["name"])))
    states = collections.Counter(p["state"] for p in snap.procs.values())
    pre.append("Procs %d  running %d  D %d  zombie %d  · OOM kills since boot %d" % (
        len(snap.procs), states.get("R", 0), states.get("D", 0), states.get("Z", 0), r["oom_kill"]))
    out.append("<pre>%s</pre>" % esc("\n".join(pre)))
    if r.get("logins"):
        out.append("Logins: " + esc(", ".join("%s@%s%s" % (lg["user"], lg["tty"], " from " + lg["from"]
                                                           if lg["from"] else "") for lg in r["logins"])))
    out.append("Active alerts: " + (esc(active_alerts) if active_alerts else "none ✅"))
    return "\n".join(out)


def _core_order(snap):
    return sorted(snap.core_pct, key=int)


def _freq_text(freqs):
    if not freqs:
        return ""
    lo, hi = "%.1f" % (min(freqs) / 1000), "%.1f" % (max(freqs) / 1000)
    return "%s GHz" % hi if lo == hi else "%s-%s GHz" % (lo, hi)


def render_cpu(snap, history=(), heatmap_above=96):
    """btop-style CPU view: total with mode split and history, then a bar per core (or a heatmap on
    machines with very many cores). `history` is [(ts, pct), ...] oldest first."""
    r = snap.raw
    c = r["cpu"]
    out = [header(snap, "CPU")]
    if c.get("model"):
        out.append(esc(c["model"]))
    if snap.cpu_pct is None:
        return "\n".join(out + ["Per-core load needs two samples; try again in a few seconds."])
    pre = []
    pre.append("Total %s %3.0f%%" % (fine_bar(snap.cpu_pct, 10), snap.cpu_pct))
    temp, freq = c.get("temp"), _freq_text(list((c.get("freq") or {}).values()))
    pre.append("  ".join(x for x in ("%d cores" % (len(c.get("cores") or {}) or r["ncpu"]), freq,
                                     "%.0f°C" % temp["c"] if temp else "") if x))
    sp = snap.cpu_split
    if sp:
        pre.append("usr %.0f%%  sys %.0f%%  iowait %.0f%%%s" % (
            sp["user"] + sp["nice"], sp["system"] + sp["irq"] + sp["softirq"], sp["iowait"],
            "  steal %.0f%%" % sp["steal"] if sp["steal"] >= 0.5 else ""))
    pre.append("load %.2f %.2f %.2f" % tuple(r["load"]))
    hist = [p for _, p in history][-30:]
    if len(hist) >= 2:
        pre.append("%-30s %s" % (spark(hist), dur(history[-1][0] - history[-len(hist)][0])))
    pre.append("")
    ids = _core_order(snap)
    pct = snap.core_pct
    if len(ids) > heatmap_above:
        row = 32
        pre.append("one block per core, ▁ idle … █ busy")
        for i in range(0, len(ids), row):
            chunk = ids[i:i + row]
            pre.append("%4s %s" % (chunk[0], "".join(level(pct[x]) for x in chunk)))
    else:
        rows = (len(ids) + 1) // 2
        for i in range(rows):
            cells = []
            for j in (i, i + rows):
                if j < len(ids):
                    cells.append("%3s %s %3.0f%%" % (ids[j], fine_bar(pct[ids[j]], 8), pct[ids[j]]))
            pre.append("  ".join(cells))
    out.append("<pre>%s</pre>" % esc("\n".join(pre)))
    busy = sorted(ids, key=lambda x: -pct[x])[:3]
    if busy and pct[busy[0]] >= 50:
        out.append("Busiest cores: " + ", ".join("%s (%.0f%%)" % (x, pct[x]) for x in busy if pct[x] >= 50)
                   + ". See /top for the processes.")
    return "\n".join(out)


def render_overview_line(snap, active_count):
    """Compact multi-host /status: one block per host."""
    r = snap.raw
    cpu = "%3.0f%%" % snap.cpu_pct if snap.cpu_pct is not None else "  ?"
    parts = ["CPU %s  RAM %3.0f%%  load %.0f" % (cpu, 100 - snap.mem_avail_pct, r["load"][0])]
    worst_disk = max(r["disks"], key=_disk_pct, default=None)
    if worst_disk:
        parts.append("disk %.0f%% %s" % (_disk_pct(worst_disk), worst_disk["mount"]))
    gl = ["GPU%d %3.0f%% %s/%s %.0f°C" % (g["index"], g["util"] or 0, gib(g["mem_used"], 0), gib(g["mem_total"], 0),
                                          g["temp"] or 0) for g in snap.gpus]
    if r.get("gpu_error"):
        gl = ["GPU ERROR"]
    lines = ["  ".join(parts)] + gl
    flag = "🚨 %d alert%s" % (active_count, "s" if active_count != 1 else "") if active_count else "✅"
    return "%s %s\n<pre>%s</pre>" % (header(snap), flag, esc("\n".join(lines)))


def render_gpu(snap):
    r = snap.raw
    if r.get("gpu_error"):
        return header(snap) + "\n<b>GPU error</b>\n<pre>%s</pre>" % esc(r["gpu_error"])
    if not snap.gpus:
        return header(snap) + ": no NVIDIA GPUs."
    out = [header(snap)]
    for g in snap.gpus:
        vp = 100.0 * g["mem_used"] / g["mem_total"] if g["mem_total"] else 0
        lines = ["GPU%d %s" % (g["index"], g["name"]),
                 "util %s %3.0f%%   mem-bw %3.0f%%" % (bar(g["util"]), g["util"] or 0, g["mem_util"] or 0),
                 "vram %s %3.0f%%   %s / %s" % (bar(vp), vp, gib(g["mem_used"]), gib(g["mem_total"])),
                 "temp %.0f°C  power %.0f/%.0fW  fan %s  throttle %s" % (
                     g["temp"] or 0, g["power"] or 0, g["power_limit"] or 0,
                     "%.0f%%" % g["fan"] if g["fan"] is not None else "-", throttle_text(g["throttle"]))]
        if g["procs"]:
            lines.append("processes:")
            for gp in sorted(g["procs"], key=lambda x: -x["mem"]):
                p = snap.procs.get(gp["pid"])
                if p:
                    lines.append(" %-7d %-8s %6s VRAM %4.0f%% CPU %s" % (
                        p["pid"], short(p["user"], 8), gib(gp["mem"]), p["cpu"], dur(p["age"])))
                    lines.append("   " + short(p["cmd"], 100))
                    lines.append("   ↳ %s  [%s]" % (snap.origin(p["pid"])[1], short(snap.chain_str(p["pid"]), 80)))
                else:
                    lines.append(" %-7d %6s VRAM  %s (not visible here)" % (gp["pid"], gib(gp["mem"]), gp["name"]))
        unattr = g["mem_used"] - g["attributed"]
        if unattr > 1 * GiB:
            lines.append("⚠ %s VRAM not attributed to a visible process (container PID namespace, or no "
                         "permission)" % gib(unattr))
        out.append("<pre>%s</pre>" % esc("\n".join(lines)))
    return "\n".join(out)


def render_top(snap, n=15, by="cpu"):
    key = {"cpu": lambda p: -p["cpu"], "mem": lambda p: -p["rss"], "gpu": lambda p: -p["vram"]}[by]
    procs = sorted(snap.user_procs(), key=key)
    if by == "gpu":
        procs = [p for p in procs if p["vram"] > 0]
        if not procs:
            return header(snap, "Top VRAM") + ": no visible GPU processes."
    title = {"cpu": "Top CPU", "mem": "Top RAM", "gpu": "Top VRAM"}[by]
    rows = [proc_line(snap, p) for p in procs[:n]]
    return "%s\n<pre>PID     USER        CPU    RSS  AGE\n%s</pre>" % (header(snap, title), esc("\n".join(rows)))


def render_new(snap, minutes=10, show_all=False):
    procs = [p for p in snap.user_procs() if p["age"] <= minutes * 60]
    total = len(procs)
    if not show_all:  # hide short-lived trivia (sleep, shells, helpers)
        procs = [p for p in procs if p["cpu"] >= 5 or p["rss"] >= 100 * 2**20 or p["vram"]]
    if not procs:
        return "%s: no significant processes started in the last %d min (%d trivial hidden; add 'all')." % (
            header(snap), minutes, total)
    groups = collections.defaultdict(list)
    for p in procs:
        groups[snap.origin(p["pid"])[1]].append(p)
    pre = []
    for label, ps in sorted(groups.items(), key=lambda kv: -sum(p["cpu"] + p["rss"] / GiB * 10 for p in kv[1])):
        pre.append("%s  (%d procs, %.0f%% CPU, %s RAM)" % (label, len(ps), sum(p["cpu"] for p in ps),
                                                         gib(sum(p["rss"] for p in ps))))
        for p in ps[:5]:
            pre.append("  %-7d %5.0f%% %6s %4s  %s" % (p["pid"], p["cpu"], gib(p["rss"]), dur(p["age"]),
                                                     short(p["cmd"], 70)))
        if len(ps) > 5:
            pre.append("  … %d more" % (len(ps) - 5))
    hidden = "" if show_all else " (%d trivial hidden; add 'all')" % (total - len(procs))
    return "%s\n%d processes started in the last %d min, by origin%s:\n<pre>%s</pre>" % (
        header(snap), len(procs), minutes, hidden, esc("\n".join(pre)))


def render_origins(snap, n=15):
    agg = collections.defaultdict(lambda: {"n": 0, "cpu": 0.0, "rss": 0, "vram": 0.0})
    for p in snap.user_procs():
        a = agg[snap.origin(p["pid"])[1]]
        a["n"] += 1
        a["cpu"] += p["cpu"]
        a["rss"] += p["rss"]
        a["vram"] += p["vram"]
    rows = sorted(agg.items(), key=lambda kv: -(kv[1]["cpu"] + kv[1]["rss"] / GiB + kv[1]["vram"] / GiB * 4))
    pre = ["  CPU%    RAM   VRAM  #proc  origin"]
    for label, a in rows[:n]:
        pre.append("%6.0f %6s %6s %5d  %s" % (a["cpu"], gib(a["rss"]), gib(a["vram"]) if a["vram"] else "-",
                                             a["n"], label))
    return "%s\n<pre>%s</pre>" % (header(snap, "usage by origin"), esc("\n".join(pre)))


def render_proc(snap, pid):
    p = snap.procs.get(pid)
    if not p:
        return None
    kids = snap.children.get(pid, [])
    desc, stack = [], list(kids)
    while stack:
        c = stack.pop()
        desc.append(c)
        stack.extend(snap.children.get(c, []))
    sub_cpu = sum(snap.procs[c]["cpu"] for c in desc if c in snap.procs)
    sub_rss = sum(snap.procs[c]["rss"] for c in desc if c in snap.procs)
    lines = [
        "pid      %d (ppid %d)  state %s  threads %d" % (p["pid"], p["ppid"], p["state"], p["threads"]),
        "user     %s   tty %s" % (p["user"], p["tty"] or "-"),
        "started  %s (%s ago)" % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p["started"])), dur(p["age"])),
        "cpu      %.0f%%   rss %s   vram %s" % (p["cpu"], gib(p["rss"]), gib(p["vram"]) if p["vram"] else "-"),
        "children %d direct, %d total (%.0f%% CPU, %s RSS)" % (len(kids), len(desc), sub_cpu, gib(sub_rss)),
        "origin   " + snap.origin(pid)[1],
        "cgroup   " + p["cgroup"],
        "cwd      " + (p["cwd"] or "(no permission)"),
        "lineage  " + snap.chain_str(pid),
        "",
        "cmd      " + p["cmd"],
        "",
        "ancestors:",
    ]
    for a in reversed(snap.ancestors(pid)[1:]):
        lines.append("  %-7d %-9s %s" % (a["pid"], short(a["user"], 9), short(a["cmd"], 80)))
    return "%s\n<pre>%s</pre>" % (header(snap), esc("\n".join(lines)))


def render_disk(snap):
    pre = []
    for d in snap.raw["disks"]:
        pct = _disk_pct(d)
        pre.append("%-12s %s %4.0f%%  %s free of %s  inodes %.0f%%  (%s)" % (
            d["mount"], bar(pct), pct, gib(d["free"]), gib(d["total"]), d["inodes_pct"], d["dev"]))
    return "%s\n<pre>%s</pre>" % (header(snap), esc("\n".join(pre) or "no local filesystems"))
