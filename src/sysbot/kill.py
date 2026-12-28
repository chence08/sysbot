"""/kill: which processes may be ended, and the messages around it. killer.py does the work on the host."""
import collections
import re

from .fmt import dur, esc, gib, short
from .render import header

# Ending these can cut the bot (and you) off from the host or take down the session everything runs in.
PROTECTED = re.compile(r"^(systemd.*|\(sd-pam\)|init|sshd.*|tailscaled|NetworkManager|wpa_supplicant|dhclient|dhcpcd"
                       r"|dbus-daemon|dbus-broker.*|containerd|dockerd|polkitd|login|gdm.*|cron|crond)$")


def refusal(snap, pid, own=()):
    """Why this process must not be killed, or None if it may be."""
    p = snap.procs.get(pid)
    if p is None:
        return "PID %d is no longer in the latest data" % pid
    if pid <= 2 or p["ppid"] == 2:
        return "PID %d (%s) is init or a kernel thread" % (pid, p["comm"])
    if pid in own:
        return "PID %d (%s) is the bot itself or its parent" % (pid, p["comm"])
    if PROTECTED.match(p["comm"]):
        return "PID %d (%s) is a system process this host needs" % (pid, p["comm"])
    return None


def sudo_owner(snap, pid):
    """The account to act as through sudo, or None if the bot's own account may signal the process."""
    me, user = snap.raw.get("me"), snap.procs[pid]["user"]
    return None if me in (None, "root", user) else user


def render_candidates(snap, n=5):
    """`/kill` without a PID: the biggest GPU and CPU processes that could be ended."""
    ok = [p for p in snap.user_procs() if refusal(snap, p["pid"]) is None]
    lines = [header(snap, "what to kill?")]
    for title, key, least in (("GPU", "vram", 1), ("CPU", "cpu", 1.0)):
        top = sorted((p for p in ok if p[key] >= least), key=lambda p: -p[key])[:n]
        lines.append("<b>%s</b>%s" % (title, "" if top else ": nothing the bot may kill"))
        for p in top:
            use = gib(p["vram"]) + " VRAM" if key == "vram" else "%.0f%% CPU" % p["cpu"]
            lines.append("<code>/kill %d %s</code>  %s · %s" % (
                p["pid"], esc(snap.label), use, esc(short(p["cmd"], 60))))
    return "\n".join(lines)


def render_preview(snap, pid, pids, tree, force):
    p = snap.procs[pid]
    vram = sum(snap.procs[x]["vram"] for x in pids)
    pre = ["pid      %d  (%s)" % (pid, p["user"]),
           "running  %s" % dur(p["age"]),
           "uses     %.0f%% CPU, %s RAM%s" % (sum(snap.procs[x]["cpu"] for x in pids),
                                            gib(sum(snap.procs[x]["rss"] for x in pids)),
                                            ", %s VRAM" % gib(vram) if vram else ""),
           "origin   " + snap.origin(pid)[1],
           "cmd      " + short(p["cmd"], 200)]
    out = [header(snap, "kill %d%s?" % (pid, " and its %d descendant(s)" % (len(pids) - 1) if tree else "")),
           "<pre>%s</pre>" % esc("\n".join(pre))]
    if tree and len(pids) > 1:
        names = collections.Counter(snap.procs[x]["comm"] for x in pids[1:])
        out.append("Descendants: " + esc(", ".join("%s×%d" % kv for kv in names.most_common(8))))
    kids = len(snap.descendants(pid))
    if kids and not tree:
        out.append("⚠ It has %d descendant(s) that may keep running (and keep their VRAM). "
                   "Add <code>tree</code> to end them too." % kids)
    kind = snap.origin(pid)[0].split(":")[0]
    if kind in ("svc", "docker", "podman", "k8s"):
        out.append("⚠ It belongs to a %s, which may restart it." % ("service" if kind == "svc" else "container"))
    others = sorted({o for o in (sudo_owner(snap, x) for x in pids) if o})
    if others:
        out.append("⚠ Belongs to %s, not to the bot's account (%s): this uses sudo." % (
            esc(", ".join(others)), esc(snap.raw["me"])))
    out.append("SIGKILL: it ends at once and can't save or clean up." if force else
               "SIGTERM: it is asked to stop and can clean up first.")
    return "\n".join(out)


def render_results(host, pid, what, results, tree, force, errors=()):
    by = collections.defaultdict(list)
    for x, outcome in sorted(results.items()):
        by[outcome].append(x)
    done = not (set(by) - {"exited", "gone"})
    icon = "✅" if done else "⚠️"
    text = {"exited": "ended", "gone": "had already exited", "alive": "still running",
            "changed": "is a different process now, left alone", "denied": "not permitted", "refused": "refused",
            "sudo": "not sent: sudo refused", "unknown": "no answer, may or may not have ended"}
    lines = ["%s <b>[%s]</b> kill %d: %s" % (icon, esc(host), pid, esc(what))]
    for outcome, pids in by.items():
        shown = ", ".join(map(str, pids[:10])) + (" and %d more" % (len(pids) - 10) if len(pids) > 10 else "")
        lines.append("%s: %s" % (shown, text.get(outcome, esc(outcome))))
    lines += ["<pre>%s</pre>" % esc(short(e, 300)) for e in errors]
    if by.get("sudo"):
        lines.append("Ending other accounts' processes needs passwordless sudo for the bot's account on this host.")
    alive = by.get("alive")
    if alive and force:
        lines.append("It is stuck in the kernel (often a driver or disk wait) and will end when that returns.")
    elif alive:
        # If the parent is gone, its leftovers have to be named one by one.
        again = ["%d %s%s force" % (pid, host, " tree" if tree else "")] if pid in alive else [
            "%d %s force" % (x, host) for x in alive[:5]]
        lines.append("Ignored SIGTERM, or still cleaning up. To force it:")
        lines += ["<code>/kill %s</code>" % esc(a) for a in again]
    return "\n".join(lines)
