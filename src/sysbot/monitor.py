"""Alert engine: compares successive snapshots of one host and emits SRE-style alerts.

Three kinds of alerts:
  * conditions (`cond`) fire once when they become true (optionally after N polls) and send a
    ✅ resolution when they clear: disk full, RAM low, GPU hot, ...
  * events (`event`) fire with a per-key cooldown: RAM jump, VRAM jump, leak, disk filling fast, ...
  * info notices (new workload, GPU job started/ended, logins, containers) are batched into one
    message per poll so a busy host doesn't flood the chat.
"""
import collections
import re
import time

from .fmt import GiB, dur, esc, gib, short, strip_html
from .render import BAD_THROTTLE, proc_line, throttle_int, throttle_text

LEVEL_ICON = {"info": "ℹ️", "warn": "⚠️", "crit": "🚨", "ok": "✅"}
RANK = {"info": 0, "warn": 1, "crit": 2}


class Monitor:
    def __init__(self, label, cfg, notify, clock=time.time):
        self.label = label
        self.cfg = cfg                     # HostConfig (or any mapping of the DEFAULTS keys)
        self.notify = notify               # notify(level, html_text)
        self.clock = clock
        self.prev = None
        self.hist = collections.deque()    # (ts, mem_used, {gpu: mem_used}, {mount: free}, {proc key: rss})
        self.conds = {}                    # key -> {"active", "count", "since", "text", "level"}
        self.cooldown = {}                 # key -> last fired ts
        self.heavy_seen = set()            # proc keys already announced (or heavy at baseline)
        self.gpu_jobs = {}                 # proc key -> {"gpus", "first", "peak", "cmd"}
        self.containers = None
        self.logins = None
        self.sig_seen = {}                 # command signature -> [last announced ts, suppressed count]
        self.fail_count = 0
        self.down = False
        self.muted_until = 0
        self._buf = None
        self.H = "<b>[%s]</b> " % esc(label)

    # ------------------------------------------------------------------ primitives
    def send(self, level, text):
        """Deliver (or batch) a message. Returns False when muted or filtered out."""
        if level not in ("crit", "ok") and self.clock() < self.muted_until:
            return False
        if level == "info" and not self.cfg["info_alerts"]:
            return False
        if level == "info" and self._buf is not None:
            self._buf.append(text)
            return True
        self.notify(level, text)
        return True

    def tier(self, key, level, text="", ok_text=None, polls=1):
        """Stateful alert with levels. `level` is None (fine), "info", "warn" or "crit".
        Fires when the level first appears (after `polls` consecutive polls) or escalates; a drop to a
        lower level is silent; returning to fine sends ✅ only if the alert was actually delivered."""
        c = self.conds.setdefault(key, {"active": False, "count": 0, "since": 0, "text": "", "level": None,
                                        "sent": False})
        if level is None:
            if c["active"] and c["sent"]:
                first_line = strip_html(c["text"]).split("\n")[0].replace(strip_html(self.H), "", 1)
                self.send("ok", ok_text or (self.H + "resolved: " + esc(first_line)))
            c.update(active=False, count=0, level=None, sent=False)
            return
        c["count"] += 1
        if not c["active"] and c["count"] < polls:
            return
        if not c["active"] or RANK[level] > RANK[c["level"]]:
            sent = self.send(level, text)
            c.update(since=c["since"] if c["active"] else self.clock(), active=True, sent=c["sent"] or sent)
        c.update(level=level, text=text)

    def cond(self, key, active, level, text, ok_text=None, polls=1):
        self.tier(key, level if active else None, text, ok_text, polls)

    def event(self, key, level, text, cooldown=600):
        now = self.clock()
        if now - self.cooldown.get(key, -1e18) < cooldown:
            return
        self.cooldown[key] = now
        self.send(level, text)

    def active(self):
        """[(level, first line, since)] for active warn/crit conditions."""
        out = []
        for c in self.conds.values():
            if c["active"] and c["level"] != "info":
                line = strip_html(c["text"]).split("\n")[0].replace(strip_html(self.H), "", 1)
                out.append((c["level"], line, c["since"]))
        return out

    def active_summary(self):
        now = self.clock()
        return "; ".join("%s %s (%s)" % (LEVEL_ICON[lv], t, dur(now - s)) for lv, t, s in self.active())

    # ------------------------------------------------------------------ collection failures
    def failed(self, err):
        self.fail_count += 1
        if self.fail_count >= self.cfg["unreachable_after"] and not self.down:
            self.down = True
            self.send("crit", self.H + "<b>unreachable</b> (%d failed polls)\n<pre>%s</pre>" % (
                self.fail_count, esc(short(err, 500))))

    # ------------------------------------------------------------------ evaluation
    def update(self, snap):
        self._buf = []
        try:
            self._update(snap)
        finally:
            buf, self._buf = self._buf, None
            if buf:  # one message per poll for all info notices
                self.notify("info", self.H + "\n\n".join(b.replace(self.H, "", 1) for b in buf))

    def _update(self, snap):
        cfg, H = self.cfg, self.H
        if self.down:
            self.send("ok", H + "reachable again after %d failed polls" % self.fail_count)
        self.down, self.fail_count = False, 0
        prev, now, r = self.prev, snap.ts, snap.raw
        first = prev is None

        if prev and abs(r["boot_time"] - prev.raw["boot_time"]) > 120:
            self.send("crit", H + "<b>host rebooted</b> (up %s)" % dur(r["uptime"]))
            first = True  # re-baseline everything
            self.hist.clear()

        rss_big = {p["key"]: p["rss"] for p in snap.procs.values() if p["rss"] >= GiB}
        self.hist.append((now, snap.mem_used, {g["index"]: g["mem_used"] for g in snap.gpus},
                          {d["mount"]: d["free"] for d in r["disks"]}, rss_big))
        keep = max(cfg["growth_window_secs"], cfg["disk_fill_window_secs"]) + 2 * cfg["poll_secs"]
        while self.hist and now - self.hist[0][0] > keep:
            self.hist.popleft()
        win = [h for h in self.hist if now - h[0] <= cfg["growth_window_secs"]]
        trend = len(win) > 1 and not first

        self._check_procs(snap, prev, first)
        self._check_cpu(snap)
        self._check_memory(snap, win, trend)
        self._check_disks(snap, now, first)
        self._check_gpus(snap, prev, win, trend)
        self._check_gpu_jobs(snap, now, first)
        self._check_fresh(snap, now, first)
        self._check_containers_logins(snap, first)
        self.prev = snap

    # ---- process table, OOM
    def _check_procs(self, snap, prev, first):
        cfg, H, r = self.cfg, self.H, snap.raw
        if prev and not first and r["oom_kill"] > prev.raw["oom_kill"]:
            n = r["oom_kill"] - prev.raw["oom_kill"]
            gone = [q for pid, q in prev.procs.items()
                    if (pid not in snap.procs or snap.procs[pid]["key"] != q["key"]) and q["rss"] >= GiB]
            gone.sort(key=lambda q: -q["rss"])
            extra = "\nLikely victim(s):\n<pre>%s</pre>" % esc("\n".join(proc_line(prev, q) for q in gone[:3])) \
                if gone else ""
            self.send("crit", H + "<b>OOM killer fired</b> %d time(s). RAM available %.0f%%.%s" % (
                n, snap.mem_avail_pct, extra))
        states = collections.Counter(p["state"] for p in snap.procs.values())
        self.cond("zombies", states.get("Z", 0) >= cfg["zombie_warn"], "warn",
                  H + "%d zombie processes" % states.get("Z", 0))
        dprocs = [p for p in snap.procs.values() if p["state"] == "D"]
        self.cond("dstate", len(dprocs) >= cfg["dstate_warn"], "warn",
                  H + "%d processes stuck in uninterruptible I/O wait (D)\n<pre>%s</pre>" % (
                      len(dprocs), esc("\n".join("%d %s" % (p["pid"], short(p["cmd"], 70)) for p in dprocs[:8]))),
                  polls=3)
        if prev and not first and len(snap.procs) - len(prev.procs) >= cfg["proc_spike"]:
            c = collections.Counter(snap.origin(pid)[1] for pid in snap.procs if pid not in prev.procs)
            self.event("procspike", "warn", H + "process count jumped %d → %d in one poll (fork storm?)\n<pre>%s</pre>"
                       % (len(prev.procs), len(snap.procs),
                          esc("\n".join("%5d  %s" % (n, lb) for lb, n in c.most_common(6)))), 300)

    # ---- CPU
    def _check_cpu(self, snap):
        cfg, H, r = self.cfg, self.H, snap.raw
        if snap.cpu_pct is not None:
            self.cond("cpu", snap.cpu_pct >= cfg["cpu_warn_pct"], "warn",
                      H + "CPU saturated: %.0f%%\n%s" % (snap.cpu_pct, self._top_brief(snap, "cpu")),
                      polls=cfg["cpu_warn_polls"])
        ld = r["load"][0] / max(1, r["ncpu"])
        self.cond("load", ld >= cfg["load_warn_per_cpu"], "warn",
                  H + "load %.0f on %d CPUs (%.1f per core)" % (r["load"][0], r["ncpu"], ld), polls=3)

    # ---- RAM, swap, leaks
    def _check_memory(self, snap, win, trend):
        cfg, H, r = self.cfg, self.H, snap.raw
        av = snap.mem_avail_pct
        level = "crit" if av < cfg["ram_avail_crit_pct"] else "warn" if av < cfg["ram_avail_warn_pct"] else None
        self.tier("ram", level, H + "%s: %.1f%% available (%s)\n%s" % (
            "<b>RAM critically low</b>" if level == "crit" else "RAM low", av, gib(r["mem"]["MemAvailable"]),
            self._top_brief(snap, "mem")))
        if trend:
            jump = snap.mem_used - min(h[1] for h in win)
            if jump >= cfg["ram_jump_gib"] * GiB:
                self.event("ramjump", "warn", H + "RAM use up <b>%s</b> in %s (now %s, %.0f%% available)\n"
                           "Biggest growers:\n<pre>%s</pre>" % (
                               gib(jump), dur(cfg["growth_window_secs"]), gib(snap.mem_used), av,
                               esc(self._rss_growers(snap, win))), 900)
        m = r["mem"]
        if m["SwapTotal"]:
            sp = 100.0 * (m["SwapTotal"] - m["SwapFree"]) / m["SwapTotal"]
            self.cond("swap", sp >= cfg["swap_warn_pct"], "warn", H + "swap %.0f%% used" % sp)
        if trend:
            old, t0 = win[0][4], win[0][0]
            for p in snap.procs.values():
                if p["key"] in old:
                    g = p["rss"] - old[p["key"]]
                    if g >= cfg["proc_rss_growth_gib"] * GiB:
                        self.event("leak:%s:%s" % p["key"], "warn",
                                   H + "process RSS grew <b>%s</b> in %s (now %s). Leak?\n<pre>%s</pre>" % (
                                       gib(g), dur(snap.ts - t0), gib(p["rss"]), esc(proc_line(snap, p))), 1800)

    # ---- disks
    def _check_disks(self, snap, now, first):
        cfg, H = self.cfg, self.H
        for d in snap.raw["disks"]:
            tot = d["used"] + d["free"]
            pct = 100.0 * d["used"] / tot if tot else 0
            mnt = d["mount"]
            level = "crit" if pct >= cfg["disk_crit_pct"] else "warn" if pct >= cfg["disk_warn_pct"] else None
            msg = "disk %s %.1f%% full" % (esc(mnt), pct)
            self.tier("disk:" + mnt, level, H + ("<b>%s</b>" % msg if level == "crit" else msg)
                      + " (%s free)" % gib(d["free"]))
            self.cond("inode:" + mnt, d["inodes_pct"] >= cfg["inode_warn_pct"], "warn",
                      H + "disk %s inodes %.0f%% used" % (esc(mnt), d["inodes_pct"]))
            dwin = [h for h in self.hist if now - h[0] <= cfg["disk_fill_window_secs"] and mnt in h[3]]
            if len(dwin) > 1 and not first:
                drop = max(h[3][mnt] for h in dwin) - d["free"]
                if drop >= cfg["disk_fill_gib"] * GiB:
                    rate = drop / max(1, now - dwin[0][0])
                    self.event("diskfill:" + mnt, "warn",
                               H + "disk %s filling fast: −%s in %s, %s left (full in ~%s)" % (
                                   esc(mnt), gib(drop), dur(now - dwin[0][0]), gib(d["free"]),
                                   dur(d["free"] / rate)), 1800)

    # ---- GPUs
    def _check_gpus(self, snap, prev, win, trend):
        cfg, H, r = self.cfg, self.H, snap.raw
        err = r.get("gpu_error")
        self.cond("gpu_err", bool(err), "crit", H + "<b>nvidia-smi failing</b>\n<pre>%s</pre>" % esc(err or ""))
        if not err and prev and len(snap.gpus) < len(prev.gpus):
            self.send("crit", H + "<b>GPU count dropped</b> %d → %d (fell off the bus?)" % (
                len(prev.gpus), len(snap.gpus)))
        for g in snap.gpus:
            i, gname = g["index"], "GPU%d (%s)" % (g["index"], g["name"].replace("NVIDIA ", ""))
            vp = 100.0 * g["mem_used"] / g["mem_total"] if g["mem_total"] else 0
            t = g["temp"] or 0
            level = "crit" if t >= cfg["gpu_temp_crit"] else "warn" if t >= cfg["gpu_temp_warn"] else None
            self.tier("gputemp:%d" % i, level, H + ("<b>%s at %.0f°C</b>" if level == "crit" else "%s hot: %.0f°C")
                      % (gname, t), polls=1 if level == "crit" else 2)
            self.cond("vram:%d" % i, vp >= cfg["vram_warn_pct"], "warn",
                      H + "%s VRAM %.0f%% full (%s/%s): OOM risk" % (gname, vp, gib(g["mem_used"]),
                                                                    gib(g["mem_total"])))
            thr = throttle_int(g["throttle"]) & BAD_THROTTLE
            self.cond("throttle:%d" % i, bool(thr), "warn",
                      H + "%s throttling: %s (%.0f°C, %.0fW)" % (gname, throttle_text(hex(thr)), t, g["power"] or 0),
                      polls=2)
            if cfg["gpu_busy_alerts"]:
                busy = (g["util"] or 0) >= cfg["gpu_busy_pct"]
                users = ", ".join(sorted({snap.origin(gp["pid"])[1] for gp in g["procs"]})) or "unattributed"
                self.cond("gpubusy:%d" % i, busy, "info",
                          H + "%s became busy: %.0f%% util, %s VRAM, used by %s" % (
                              gname, g["util"] or 0, gib(g["mem_used"]), esc(users)),
                          ok_text=H + "%s idle again (%.0f%% util, %s VRAM)" % (
                              gname, g["util"] or 0, gib(g["mem_used"])),
                          polls=cfg["gpu_busy_polls"])
            if trend:
                jump = g["mem_used"] - min(h[2].get(i, g["mem_used"]) for h in win)
                if jump >= cfg["vram_jump_gib"] * GiB:
                    who = sorted(g["procs"], key=lambda x: -x["mem"])
                    detail = "\n".join(proc_line(snap, snap.procs[gp["pid"]]) for gp in who[:4]
                                       if gp["pid"] in snap.procs) or "(no visible process; other PID namespace)"
                    self.event("vramjump:%d" % i, "warn", H + "%s VRAM up <b>%s</b> in %s → %s/%s\n<pre>%s</pre>" % (
                        gname, gib(jump), dur(cfg["growth_window_secs"]), gib(g["mem_used"]), gib(g["mem_total"]),
                        esc(detail)), 900)

    def _check_gpu_jobs(self, snap, now, first):
        H = self.H
        cur = {}
        for g in snap.gpus:
            for gp in g["procs"]:
                p = snap.procs.get(gp["pid"])
                key = p["key"] if p else (gp["pid"], 0)
                cur.setdefault(key, {"gpus": [], "mem": 0, "p": p, "name": gp["name"]})
                cur[key]["gpus"].append(g["index"])
                cur[key]["mem"] += gp["mem"]
        if not first:
            for key, v in cur.items():
                if key not in self.gpu_jobs:
                    p = v["p"]
                    body = (proc_line(snap, p) + "\n  lineage: " + snap.chain_str(p["pid"])) if p else \
                        "%d %s (not visible)" % (key[0], v["name"])
                    self.send("info", H + "🎮 <b>new GPU job</b> on GPU%s using %s VRAM\n<pre>%s</pre>" % (
                        ",".join(map(str, v["gpus"])), gib(v["mem"]), esc(body)))
            for key, v in self.gpu_jobs.items():
                if key not in cur:
                    alive = key[0] in snap.procs and snap.procs[key[0]]["key"] == key
                    self.send("info", H + "GPU job %s on GPU%s (pid %d, ran %s, peak %s VRAM)\n<pre>%s</pre>" % (
                        "released the GPU" if alive else "ended", ",".join(map(str, v["gpus"])), key[0],
                        dur(now - v["first"]), gib(v["peak"]), esc(short(v["cmd"], 150))))
        jobs = {}
        for key, v in cur.items():
            old = self.gpu_jobs.get(key)
            jobs[key] = {"gpus": v["gpus"], "first": old["first"] if old else now,
                         "peak": max(v["mem"], old["peak"] if old else 0),
                         "cmd": v["p"]["cmd"] if v["p"] else v["name"]}
        self.gpu_jobs = jobs

    # ---- new / newly heavy processes
    def _check_fresh(self, snap, now, first):
        cfg = self.cfg
        heavy = [p for p in snap.procs.values() if p["age"] >= cfg["new_proc_min_age"] and snap.is_heavy(p, cfg)]
        if first:
            self.heavy_seen = {p["key"] for p in heavy}
            return
        ign = re.compile(cfg["new_proc_ignore"])
        fresh = [p for p in heavy if p["key"] not in self.heavy_seen and not ign.match(p["comm"])]
        self.heavy_seen.update(p["key"] for p in fresh)
        fresh = [p for p in fresh if self._first_of_kind(p, now)]
        if fresh:
            self._announce_fresh(snap, fresh)
        self.heavy_seen &= {p["key"] for p in snap.procs.values()}

    def _first_of_kind(self, p, now):
        """Suppress re-announcing the same command (e.g. a batch job relaunched every minute)."""
        sig = (p["user"], re.sub(r"[0-9a-f]{8,}|\d+", "#", p["cmd"])[:120])
        last = self.sig_seen.get(sig)
        if last and now - last[0] < self.cfg["repeat_cooldown_secs"]:
            last[1] += 1
            return False
        p["repeats"] = last[1] if last else 0
        self.sig_seen[sig] = [now, 0]
        if len(self.sig_seen) > 5000:
            self.sig_seen = {k: v for k, v in self.sig_seen.items()
                             if now - v[0] < self.cfg["repeat_cooldown_secs"]}
        return True

    def _announce_fresh(self, snap, fresh):
        groups = collections.defaultdict(list)
        for p in fresh:
            groups[snap.origin(p["pid"])[1]].append(p)
        parts, shown = [], 0
        for label, ps in sorted(groups.items(), key=lambda kv: -sum(p["cpu"] for p in kv[1])):
            ps.sort(key=lambda p: -(p["cpu"] + p["rss"] / GiB * 10 + p["vram"] / GiB * 20))
            vram = sum(p["vram"] for p in ps)
            parts.append("%s: %d proc%s, %.0f%% CPU, %s RAM%s" % (
                label, len(ps), "s" if len(ps) > 1 else "", sum(p["cpu"] for p in ps),
                gib(sum(p["rss"] for p in ps)), ", %s VRAM" % gib(vram) if vram else ""))
            for p in ps[:3]:
                if shown >= self.cfg["max_listed"]:
                    break
                shown += 1
                parts.append(proc_line(snap, p, origin=False))
                if p.get("repeats"):
                    parts.append("  (same command started %d more times since the last alert)" % p["repeats"])
                parts.append("  lineage: " + short(snap.chain_str(p["pid"]), 100))
                if p["cwd"]:
                    parts.append("  cwd: " + p["cwd"])
            if len(ps) > 3:
                parts.append("  … %d more from this origin" % (len(ps) - 3))
        young = all(p["age"] < 900 for p in fresh)
        title = "🆕 <b>new workload</b>" if young else "📈 <b>process(es) became heavy</b>"
        self.send("info", self.H + "%s: %d process%s\n<pre>%s</pre>" % (
            title, len(fresh), "es" if len(fresh) > 1 else "", esc("\n".join(parts))))

    # ---- containers, logins
    def _check_containers_logins(self, snap, first):
        cfg, H, r = self.cfg, self.H, snap.raw
        conts = {}
        for p in snap.procs.values():
            key, label = snap.origin(p["pid"])
            if key.startswith(("docker:", "podman:", "k8s:")):
                conts[key] = label
        if self.containers is not None and not first and cfg["container_alerts"]:
            def grouped(keys, src):  # "3× entrypoint.sh" instead of three lines
                c = collections.Counter(re.sub(r"^\S+ [0-9a-f]{12}( · )?", "", src[k]) or src[k] for k in keys)
                return "\n".join("  %s%s" % ("%d× " % n if n > 1 else "", short(lb, 70)) for lb, n in c.most_common(8))
            started = conts.keys() - self.containers.keys()
            stopped = self.containers.keys() - conts.keys()
            lines = []
            if started:
                lines.append("🐳 %d container(s) started:\n%s" % (len(started), grouped(started, conts)))
            if stopped:
                lines.append("🐳 %d container(s) stopped:\n%s" % (len(stopped), grouped(stopped, self.containers)))
            if lines:
                self.send("info", H + "<pre>%s</pre>" % esc("\n".join(lines)))
        self.containers = conts
        logins = {(lg["user"], lg["tty"], lg["from"]) for lg in r.get("logins", [])}
        if self.logins is not None and not first:
            for u, tty, src in sorted(logins - self.logins):
                self.send("info", H + "🔑 login: <b>%s</b> on %s%s" % (esc(u), esc(tty),
                                                                     " from " + esc(src) if src else ""))
        self.logins = logins

    # ---- helpers
    def _top_brief(self, snap, by, n=5):
        key = (lambda p: -p["cpu"]) if by == "cpu" else (lambda p: -p["rss"])
        ps = sorted(snap.procs.values(), key=key)[:n]
        return "<pre>%s</pre>" % esc("\n".join("%-7d %5.0f%% %6s %s  %s" % (
            p["pid"], p["cpu"], gib(p["rss"]), short(p["comm"], 15), snap.origin(p["pid"])[1]) for p in ps))

    def _rss_growers(self, snap, win, n=5):
        old = win[0][4]
        g = sorted(((p["rss"] - old.get(p["key"], 0), p) for p in snap.procs.values() if p["rss"] >= GiB),
                   key=lambda x: -x[0])
        return "\n".join("+%-6s %-7d %s  %s" % (gib(d), p["pid"], short(p["comm"], 15), snap.origin(p["pid"])[1])
                         for d, p in g[:n] if d > 0) or "(spread across many small processes)"
