"""A collector snapshot enriched with deltas, GPU attribution and process origins."""
import collections
import re

from .fmt import GiB, short

CPU_FIELDS = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")


class Snapshot:
    """One collector result for host `label`, enriched using the previous snapshot (if any)."""

    def __init__(self, raw, prev=None, label=None):
        self.raw = raw
        self.ts = raw["ts"]
        self.host = raw["host"]
        self.label = label or raw["host"]
        clk = raw["clk_tck"]
        self.procs = {}
        for p in raw["procs"]:
            p["key"] = (p["pid"], p["start_ticks"])
            p["started"] = raw["boot_time"] + p["start_ticks"] / clk
            p["age"] = self.ts - p["started"]
            p["vram"] = 0.0
            p["gpus"] = []
            self.procs[p["pid"]] = p
        self.children = collections.defaultdict(list)
        for p in self.procs.values():
            self.children[p["ppid"]].append(p["pid"])

        same_boot = prev is not None and prev.raw["boot_time"] == raw["boot_time"]
        self.cpu_pct = None
        self.cpu_split = {}   # user/system/iowait/steal/... as % of all CPU time
        self.core_pct = {}    # core id (str) -> busy %
        if same_boot:
            dt = raw["cpu"]["total"] - prev.raw["cpu"]["total"]
            di = raw["cpu"]["idle"] - prev.raw["cpu"]["idle"]
            if dt > 0:
                self.cpu_pct = 100.0 * (1 - di / dt)
                old, new = prev.raw["cpu"].get("fields"), raw["cpu"].get("fields")
                if old and new:
                    self.cpu_split = {k: 100.0 * (b - a) / dt for k, a, b in zip(CPU_FIELDS, old, new, strict=False)}
            prev_cores = prev.raw["cpu"].get("cores") or {}
            for c, (t, i) in (raw["cpu"].get("cores") or {}).items():
                if c in prev_cores and t > prev_cores[c][0]:
                    pt, pi = prev_cores[c]
                    self.core_pct[c] = max(0.0, min(100.0, 100.0 * (1 - (i - pi) / (t - pt))))
        wall = (self.ts - prev.ts) if same_boot else 0
        for p in self.procs.values():
            q = prev.procs.get(p["pid"]) if same_boot else None
            if q is not None and q["key"] == p["key"] and wall > 0:
                p["cpu"] = max(0.0, 100.0 * (p["cpu_ticks"] - q["cpu_ticks"]) / clk / wall)
            elif p["age"] > 1:
                p["cpu"] = 100.0 * p["cpu_ticks"] / clk / p["age"]  # lifetime average
            else:
                p["cpu"] = 0.0

        self.gpus = raw.get("gpus") or []
        for g in self.gpus:
            g["attributed"] = 0.0
            for gp in g["procs"]:
                g["attributed"] += gp["mem"]
                p = self.procs.get(gp["pid"])
                if p:
                    p["vram"] += gp["mem"]
                    p["gpus"].append(g["index"])
        self.tty_from = {lg["tty"]: lg["from"] for lg in raw.get("logins", [])}
        self._origin = {}

    # ---- derived values
    @property
    def mem_used(self):
        m = self.raw["mem"]
        return m["MemTotal"] - m["MemAvailable"]

    @property
    def mem_avail_pct(self):
        m = self.raw["mem"]
        return 100.0 * m["MemAvailable"] / m["MemTotal"] if m["MemTotal"] else 100.0

    def user_procs(self):
        """Processes excluding kernel threads."""
        return [p for p in self.procs.values() if p["ppid"] != 2 and p["pid"] != 2]

    def descendants(self, pid):
        """Every pid below `pid`, parents before children."""
        out, queue = [], list(self.children.get(pid, []))
        while queue:
            c = queue.pop(0)
            if c != pid and c not in out:
                out.append(c)
                queue.extend(self.children.get(c, []))
        return out

    def ancestors(self, pid, limit=15):
        """[proc, parent, grandparent, ...] up to (not including) pid 1."""
        chain, seen = [], set()
        p = self.procs.get(pid)
        while p and p["pid"] not in seen and len(chain) < limit:
            seen.add(p["pid"])
            chain.append(p)
            if p["ppid"] in (0, 1):
                break
            p = self.procs.get(p["ppid"])
        return chain

    def chain_str(self, pid):
        """Lineage like 'sshd ▸ bash×2 ▸ tmux: server ▸ python3'."""
        out = []
        for n in (p["comm"] for p in reversed(self.ancestors(pid))):
            if out and out[-1][0] == n:
                out[-1][1] += 1
            else:
                out.append([n, 1])
        return " ▸ ".join(n if c == 1 else "%s×%d" % (n, c) for n, c in out)

    def origin(self, pid):
        """(key, label): where a process came from: container, service, login session, user unit..."""
        if pid not in self._origin:
            self._origin[pid] = self._classify(pid)
        return self._origin[pid]

    def _classify(self, pid):
        p = self.procs.get(pid)
        if p is None:
            return ("gone", "not visible (other PID namespace, or exited)")
        cg = p["cgroup"]
        anc = self.ancestors(pid)
        comms = {a["comm"] for a in anc}

        m = re.search(r"docker-([0-9a-f]{12,64})\.scope|/docker/([0-9a-f]{12,64})", cg)
        if m:
            cid = m.group(1) or m.group(2)
            d = self.raw.get("docker", {}).get(cid)
            if d:
                return ("docker:" + cid[:12], "🐳 %s (%s)" % (d["name"], d["image"]))
            # No docker socket access: name it by id + the container's entrypoint
            entry = next((a["cmd"] for a in anc
                          if self.procs.get(a["ppid"], {}).get("comm", "").startswith("containerd-shim")), "")
            return ("docker:" + cid[:12], "🐳 %s%s" % (cid[:12], " · " + short(entry, 45) if entry else ""))
        m = re.search(r"libpod-([0-9a-f]{12,64})\.scope", cg)
        if m:
            return ("podman:" + m.group(1)[:12], "🦭 podman %s" % m.group(1)[:12])
        if "kubepods" in cg:
            m = re.search(r"pod([0-9a-f_\-]{8,})", cg)
            pod = m.group(1)[:12] if m else "?"
            return ("k8s:" + pod, "☸ k8s pod " + pod)
        m = re.search(r"/system\.slice/([^/]+)\.service", cg)
        if m:
            return ("svc:" + m.group(1), "⚙️ service " + m.group(1))
        m = re.search(r"(session-[^/]+)\.scope", cg)
        if m:
            ip = self._login_ip(anc)
            via_ssh = any(a["comm"].startswith("sshd") for a in anc)
            via = ("ssh " + ip) if ip else "ssh" if via_ssh else "cron" if "cron" in comms else "login"
            mux = next((x for x in ("tmux: server", "tmux", "screen", "SCREEN") if x in comms), None)
            return ("sess:" + m.group(1),
                    "👤 %s · %s%s" % (p["user"], via, (" · " + mux.split(":")[0].lower()) if mux else ""))
        if re.search(r"user@\d+\.service", cg):
            leaf = cg.rstrip("/").rsplit("/", 1)[-1]
            leaf = re.sub(r"-[0-9a-f\-]{8,}|\.scope$|\.service$", "", leaf)
            return ("usr:%s:%s" % (p["user"], leaf), "👤 %s · user-%s" % (p["user"], leaf))
        if "cron" in comms or "crond" in comms:
            return ("cron", "⏰ cron")
        if p["ppid"] == 2 or p["pid"] == 2:
            return ("kernel", "🧩 kernel thread")
        if cg.endswith("init.scope") or p["pid"] == 1:
            return ("init", "init")
        return ("cg:" + cg, "cgroup " + (cg or "?"))

    def _login_ip(self, anc):
        for a in anc:
            if a["tty"] and a["tty"] in self.tty_from:
                return self.tty_from[a["tty"]]
            m = re.match(r"sshd(?:-session)?: \S+@(pts/\d+)", a["cmd"])
            if m and m.group(1) in self.tty_from:
                return self.tty_from[m.group(1)]
        return None

    def is_heavy(self, p, cfg):
        return p["cpu"] >= cfg["heavy_cpu_pct"] or p["rss"] >= cfg["heavy_rss_gib"] * GiB or p["vram"] > 0
