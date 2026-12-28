"""The bot: one Telegram chat interface over many monitored hosts."""
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time

from . import __version__, handover, kill, service
from .fmt import dur, esc, short, strip_html
from .host import HostWorker, SudoError
from .lifecycle import HEARTBEATS, LAST_WORDS, State, beat, comeback_message, guarded, sd_notify, watchdog_loop
from .monitor import LEVEL_ICON
from .render import (
    render_cpu,
    render_disk,
    render_gpu,
    render_new,
    render_origins,
    render_overview_line,
    render_proc,
    render_status,
    render_top,
)
from .snapshot import Snapshot
from .telegram import Telegram, command_of

log = logging.getLogger("sysbot")

COMMANDS = [
    ("status", "Overview of all hosts, or one: /status HOST"),
    ("hosts", "Monitored hosts and their state"),
    ("cpu", "Per-core CPU load, clocks and temperature [HOST]"),
    ("gpu", "GPU detail and GPU processes [HOST]"),
    ("top", "Top CPU processes [HOST] [N]"),
    ("mem", "Top RAM processes [HOST] [N]"),
    ("vram", "Top VRAM processes [HOST] [N]"),
    ("new", "Recently started processes [HOST] [MIN] [all]"),
    ("origins", "Usage grouped by origin [HOST]"),
    ("proc", "Process detail: /proc PID [HOST]"),
    ("disk", "Filesystems [HOST]"),
    ("alerts", "Active alerts [HOST]"),
    ("mute", "Mute non-critical alerts [HOST] [MIN]"),
    ("unmute", "Unmute [HOST]"),
    ("config", "Effective settings for a host"),
    ("kill", "End a process: /kill PID [HOST] [tree] [force], or all GPU ones: /kill gpu [HOST]"),
    ("handover", "Move the bot to another host: /handover HOST"),
    ("help", "Help"),
]
FLAGS = {"/new": {"all"}, "/handover": {"confirm"}, "/kill": {"confirm", "tree", "force", "gpu"}}
CONFIRM_SECS = 120
EX_CONFIG, EX_TEMPFAIL = 78, 75


class Bot:
    def __init__(self, config, dry_run=False, telegram=None, collectors=None):
        self.cfg = config
        self.dry = dry_run
        self.quiet = False
        self.tg = None if dry_run or config.token == "" and telegram is None else (telegram or Telegram(config.token))
        self.state = State(config.state_dir)
        self._last_state_write = 0
        collectors = collectors or {}
        self.workers = [HostWorker(h, self._notify, on_snapshot=self._snapshot_done,
                                   collector=collectors.get(h.name)) for h in config.hosts]
        self.by_name = {w.name.lower(): w for w in self.workers}
        self.here = handover.local_name(config)
        self.remote_run = handover.run_remote
        self._pending = None                     # (host name, expiry) awaiting /handover HOST confirm
        self.vram_settle_secs = 3                # the driver frees VRAM shortly after a process ends
        self._pending_kill = None                # what /kill ... confirm will do; see _kill_cmd
        self._handover_busy = threading.Lock()
        self._poll_pause = threading.Event()     # set: telegram_loop confirms what it read, then idles
        self._poll_acked = threading.Event()
        self.handed_over = False
        self._exit = os._exit

    # ------------------------------------------------------------------ output
    def _notify(self, level, text):
        if self.quiet:
            return
        msg = "%s %s" % (LEVEL_ICON.get(level, ""), text)
        if self.tg is not None:
            log.info("alert [%s]: %s", level, short(strip_html(text).replace("\n", " | "), 300))
        if self.tg is None:
            print("---- [%s] %s\n%s\n" % (level, time.strftime("%H:%M:%S"), strip_html(msg)), flush=True)
            return
        for c in self.cfg.chat_ids:
            self.tg.send(c, msg)

    def _say(self, text):
        """Message every chat regardless of `quiet` (handover progress)."""
        if self.tg is None:
            print(strip_html(text), flush=True)
            return
        for c in self.cfg.chat_ids:
            self.tg.send(c, text)

    def _snapshot_done(self, worker):
        now = time.time()
        if self.dry or now - self._last_state_write < 10:
            return
        self._last_state_write = now
        self.state.write(self.boots())

    def boots(self):
        return {w.name: w.snap.raw["boot_time"] for w in self.workers if w.snap is not None}

    def hosts_desc(self):
        names = [w.name for w in self.workers]
        return "<b>%s</b>" % esc(", ".join(names)) if len(names) <= 6 else "%d hosts" % len(names)

    # ------------------------------------------------------------------ commands
    def help_text(self):
        lines = ["<b>sysbot %s</b>, watching %s" % (__version__, self.hosts_desc()), ""]
        lines += ["/%s: %s" % (c, esc(d)) for c, d in COMMANDS]
        lines += ["", "Without HOST, commands cover every host."]
        return "\n".join(lines)

    def _select(self, cmd, args):
        """Split args into (workers, numbers, flags) or return an error string."""
        sel, nums, flags = [], [], set()
        for a in args:
            w = self.by_name.get(a.lower())
            if w is not None:
                if w not in sel:
                    sel.append(w)
            elif a.lstrip("-").isdigit():
                nums.append(int(a))
            elif a.lower() in FLAGS.get(cmd, ()):
                flags.add(a.lower())
            else:
                return "Unknown host or argument %r. Hosts: %s" % (esc(a), esc(", ".join(w.name for w in self.workers)))
        return sel or list(self.workers), nums, flags

    def _snap_or_reason(self, w):
        with w.lock:
            snap = w.snap
        if snap is None:
            return None, "<b>[%s]</b> no data yet%s" % (esc(w.name), ": " + esc(w.last_error) if w.last_error else "")
        note = ""
        if time.time() - snap.ts > 3 * w.host["poll_secs"]:
            note = "\n⚠ data is %s old%s" % (dur(time.time() - snap.ts),
                                             ": " + esc(w.last_error) if w.last_error else "")
        return snap, note

    def handle(self, text):
        cmd, args = command_of(text)
        if cmd is None:
            return None
        if cmd in ("/start", "/help"):
            return self.help_text()
        picked = self._select(cmd, args)
        if isinstance(picked, str):
            return picked
        workers, nums, flags = picked
        explicit = len(workers) < len(self.workers) or len(self.workers) == 1

        if cmd == "/hosts":
            return self._hosts_text()
        if cmd == "/handover":
            return self._handover_cmd(workers if explicit else [], flags)
        if cmd == "/kill":
            return self._kill_cmd(workers, nums, flags)
        if cmd == "/mute":
            minutes = nums[0] if nums else 60
            for w in workers:
                w.monitor.muted_until = time.time() + minutes * 60
            return "🔕 Non-critical alerts muted for %d min on %s (critical alerts still arrive)." % (
                minutes, esc(", ".join(w.name for w in workers)))
        if cmd == "/unmute":
            for w in workers:
                w.monitor.muted_until = 0
            return "🔔 Alerts unmuted on %s." % esc(", ".join(w.name for w in workers))
        if cmd == "/config":
            if not explicit:
                return "Usage: /config HOST. Hosts: %s" % esc(", ".join(w.name for w in self.workers))
            h = workers[0].host
            return "<b>[%s]</b> → <code>%s</code>\n<pre>%s</pre>" % (
                esc(h.name), esc(h.target), esc("\n".join("%s = %r" % kv for kv in sorted(h.opts.items()))))
        if cmd == "/alerts":
            out = []
            for w in workers:
                s = w.monitor.active_summary()
                out.append("<b>[%s]</b> %s" % (esc(w.name), esc(s) if s else "no active alerts ✅"))
            return "\n".join(out)
        if cmd == "/proc":
            if not nums:
                return "Usage: /proc PID [HOST]"
            found = []
            for w in workers:
                snap, note = self._snap_or_reason(w)
                if snap is not None:
                    r = render_proc(snap, nums[0])
                    if r:
                        found.append(r + note)
            return "\n\n".join(found) or "PID %d not found on %s." % (nums[0], esc(", ".join(w.name for w in workers)))

        renderers = {
            "/status": None,
            "/cpu": lambda s, w: render_cpu(s, list(w.cpu_hist)),
            "/gpu": lambda s, w: render_gpu(s),
            "/top": lambda s, w: render_top(s, nums[0] if nums else (12 if explicit else 5), "cpu"),
            "/mem": lambda s, w: render_top(s, nums[0] if nums else (12 if explicit else 5), "mem"),
            "/vram": lambda s, w: render_top(s, nums[0] if nums else 10, "gpu"),
            "/new": lambda s, w: render_new(s, nums[0] if nums else 10, "all" in flags),
            "/origins": lambda s, w: render_origins(s, nums[0] if nums else (15 if explicit else 8)),
            "/disk": lambda s, w: render_disk(s),
        }
        if cmd not in renderers:
            return "Unknown command. /help"
        out = []
        for w in workers:
            snap, note = self._snap_or_reason(w)
            if snap is None:
                out.append("🔴 " + note)
                continue
            if cmd == "/status":
                out.append((render_status(snap, w.monitor.active_summary()) if explicit else
                            render_overview_line(snap, len(w.monitor.active()))) + note)
            else:
                out.append(renderers[cmd](snap, w) + note)
        return "\n\n".join(out)

    # ------------------------------------------------------------------ kill
    def _kill_cmd(self, workers, nums, flags):
        allowed = [w for w in workers if w.host["allow_kill"]]
        if not allowed:
            return ("/kill is off for %s. Set <code>allow_kill = true</code> for the host in the bot's config, "
                    "then restart the bot." % esc(", ".join(w.name for w in workers)))
        if "gpu" in flags:
            if nums:
                return "Use either a PID or <code>gpu</code> (every GPU process), not both."
            if "confirm" in flags:
                return self._kill_confirm(workers, "gpu", True, "force" in flags)
            return self._kill_gpu_preview(allowed, "force" in flags)
        if not nums:
            out = []
            for w in allowed:
                snap, note = self._snap_or_reason(w)
                out.append(note if snap is None else kill.render_candidates(snap) + note)
            return "\n\n".join(out)
        if len(nums) != 1:
            return "One PID at a time: /kill PID [HOST] [tree] [force]"
        pid, tree, force = nums[0], "tree" in flags, "force" in flags
        if "confirm" in flags:
            return self._kill_confirm(workers, pid, tree, force)

        self._pending_kill = None
        found = [(w, w.snap) for w in allowed if w.snap is not None and pid in w.snap.procs]
        if not found:
            return "PID %d not found on %s. Try /kill for a list." % (pid, esc(", ".join(w.name for w in allowed)))
        if len(found) > 1:
            return "PID %d exists on %s. Name the host: /kill %d HOST" % (
                pid, esc(", ".join(w.name for w, _ in found)), pid)
        w, snap = found[0]
        pids = [pid] + (snap.descendants(pid) if tree else [])
        own = {os.getpid(), os.getppid()} if w.host.local else set()
        for p in pids:
            why = kill.refusal(snap, p, own)
            if why:
                return "❌ Not killing %d on <b>%s</b>: %s" % (pid, esc(w.name), esc(why))
        cmd = " ".join(["/kill", str(pid), w.name] + ["tree"] * tree + ["force"] * force + ["confirm"])
        # Remember these exact processes (pid + start time): confirming can't hit anything else.
        self._pending_kill = {"key": (w.name, pid, tree, force), "expires": time.time() + CONFIRM_SECS,
                              "targets": [(p, snap.procs[p]["start_ticks"]) for p in pids],
                              "owners": {p: kill.sudo_owner(snap, p) for p in pids},
                              "what": short(snap.procs[pid]["cmd"], 80)}
        return "%s\n\nTo go ahead, send within %d min:\n<code>%s</code>" % (
            kill.render_preview(snap, pid, pids, tree, force), CONFIRM_SECS // 60, esc(cmd))

    def _kill_gpu_preview(self, allowed, force):
        self._pending_kill = None
        busy = [w for w in allowed if w.snap is not None and any(g["procs"] for g in w.snap.gpus)]
        if not busy:
            return "No GPU processes on %s." % esc(", ".join(w.name for w in allowed))
        if len(busy) > 1:
            return "Name one host: " + ", ".join("<code>/kill gpu %s</code>" % esc(w.name) for w in busy)
        w = busy[0]
        snap = w.snap
        own = {os.getpid(), os.getppid()} if w.host.local else set()
        roots, pids, skipped = kill.gpu_targets(snap, own)
        text = kill.render_gpu_preview(snap, roots, pids, skipped, force)
        if not pids:
            return text
        self._pending_kill = {"key": (w.name, "gpu", True, force), "expires": time.time() + CONFIRM_SECS,
                              "targets": [(p, snap.procs[p]["start_ticks"]) for p in pids],
                              "owners": {p: kill.sudo_owner(snap, p) for p in pids},
                              "what": "all GPU processes"}
        return "%s\n\nTo go ahead, send within %d min:\n<code>/kill gpu %s%s confirm</code>" % (
            text, CONFIRM_SECS // 60, esc(w.name), " force" if force else "")

    def _kill_confirm(self, workers, pid, tree, force):
        if self.tg is None:
            return "Only the running bot can kill processes (this is a query or dry run)."
        job, w = self._pending_kill, workers[0]
        if (len(workers) != 1 or not job or job["key"] != (w.name, pid, tree, force)
                or time.time() > job["expires"]):
            return "Nothing to confirm. Send /kill %s first (same host and options) to see what it would end." % pid
        self._pending_kill = None
        threading.Thread(target=self._kill, args=(w, job), daemon=True, name="kill").start()
        return "Sending %s to %d process(es) on <b>%s</b>…" % (
            "SIGKILL" if force else "SIGTERM", len(job["targets"]), esc(w.name))

    def _kill(self, w, job):
        _, pid, tree, force = job["key"]
        sig = "KILL" if force else "TERM"
        log.warning("[%s] SIG%s to %s: %s", w.name, sig, [p for p, _ in job["targets"]], job["what"])
        results, errors = {}, []
        for owner in dict.fromkeys(job["owners"].values()):   # one run per account that has to act
            batch = [t for t in job["targets"] if job["owners"][t[0]] == owner]
            try:
                results.update(w.collector.kill(batch, sig, owner=owner))
            except Exception as e:
                log.warning("[%s] kill failed: %s", w.name, e)
                results.update({p: "sudo" if isinstance(e, SudoError) else "unknown" for p, _ in batch})
                errors.append(str(e))
        log.info("[%s] kill results: %s", w.name, results)
        text = kill.render_results(w.name, pid, job["what"], results, tree, force, errors)
        if pid == "gpu":
            text += "\n" + self._vram_after(w)
        self._say(text)

    def _vram_after(self, w):
        """Look at the GPUs again: processes may restart, and some VRAM may belong to ones we can't see."""
        before = w.snap
        time.sleep(self.vram_settle_secs)
        try:
            return kill.render_vram_change(before, Snapshot(w.collector.collect(), label=w.name))
        except Exception as e:
            return "Could not re-read the GPUs: %s" % esc(short(e, 200))

    # ------------------------------------------------------------------ handover
    def _handover_cmd(self, workers, flags):
        if len(workers) != 1:
            others = [w.name for w in self.workers if not w.host.local]
            return ("The bot runs on <b>%s</b>. Move it with /handover HOST (one of: %s). The host needs a "
                    "standby copy of sysbot with the same bot token." % (esc(self.here), esc(", ".join(others))))
        w = workers[0]
        if "confirm" not in flags:
            ok, lines = handover.preflight(w.host, self.cfg, self.here, run=self.remote_run)
            body = "\n".join(esc(x) for x in lines)
            if not ok:
                self._pending = None
                return "❌ <b>%s can't take over yet</b>\n%s" % (esc(w.name), body)
            self._pending = (w.name, time.time() + CONFIRM_SECS)
            return ("<b>Ready to move the bot from %s to %s</b>\n%s\n\nSend /handover %s confirm within %d min."
                    % (esc(self.here), esc(w.name), body, esc(w.name), CONFIRM_SECS // 60))
        if self.tg is None:
            return "Only the running bot can hand over (this is a query or dry run)."
        if not self._pending or self._pending[0] != w.name or time.time() > self._pending[1]:
            return "Send /handover %s first: it checks the host, then asks you to confirm." % esc(w.name)
        if not self._handover_busy.acquire(blocking=False):
            return "A handover is already in progress."
        self._pending = None
        threading.Thread(target=self._handover, args=(w,), daemon=True, name="handover").start()
        return "🔀 Moving the bot to <b>%s</b>. This takes about a minute." % esc(w.name)

    def _handover(self, w):
        try:
            self._handover_steps(w)
        except Exception as e:
            log.exception("handover failed")
            self._resume_after_failed_handover("%s: %s" % (type(e).__name__, e), w.name)
        finally:
            if not self.handed_over:
                self._handover_busy.release()

    def _handover_steps(self, w):
        ok, lines = handover.preflight(w.host, self.cfg, self.here, run=self.remote_run)
        if not ok:
            self._say("❌ <b>Handover to %s cancelled</b>\n%s" % (esc(w.name), "\n".join(esc(x) for x in lines)))
            return
        # Stop reading Telegram first, so the copy on the target is the only one polling.
        self._poll_acked.clear()
        self._poll_pause.set()
        self._poll_acked.wait(30)
        self.quiet = True
        req = json.dumps({"from": self.here, "to": w.name,
                          "state": {"alive": time.time(), "pid": os.getpid(), "hosts": self.boots()}})
        log.info("handing over to %s", w.name)
        rc, out, err = self.remote_run(w.host, "handover-receive", data=req, timeout=240)
        res = handover.last_json(out) or {}
        if not res.get("ok"):
            why = res.get("error") or (err or out).strip()[-300:] or "exit %s" % rc
            self._resume_after_failed_handover(why, w.name)
            return
        self.handed_over = True
        log.info("handed over to %s; retiring this copy", w.name)
        stop = handover.retire_here(handover.is_service_main_pid())
        msg = ("🔀 <b>%s</b> is now a standby; the bot runs on <b>%s</b>. Move it back with /handover %s."
               % (esc(self.here), esc(w.name), esc(self.here)))
        if self.tg is not None:
            self.tg.send_now(self.cfg.chat_ids, msg)
        if stop:
            service.systemctl("stop", "--no-block", service.UNIT_NAME)
        else:
            self._exit(0)

    def _resume_after_failed_handover(self, why, name):
        self.quiet = False
        self._poll_pause.clear()
        log.warning("handover to %s failed: %s", name, why)
        self._say("❌ <b>Handover to %s failed</b>: %s\nThe bot keeps running on <b>%s</b>." % (
            esc(name), esc(why), esc(self.here)))

    def _hosts_text(self):
        lines = ["The bot runs on <b>%s</b>." % esc(self.here)]
        for w in self.workers:
            snap = w.snap
            if snap is None or (w.last_error and time.time() - snap.ts > 3 * w.host["poll_secs"]):
                state = "🔴 " + esc(w.last_error or "no data yet")
            else:
                n = len(w.monitor.active())
                state = "%s up %s, %d CPU, %d GPU%s" % ("🚨 %d alert%s ·" % (n, "s" if n > 1 else "") if n else "✅",
                                                         dur(snap.raw["uptime"]), snap.raw["ncpu"], len(snap.gpus),
                                                         " · muted" if w.monitor.muted_until > time.time() else "")
            lines.append("<b>%s</b> (<code>%s</code>): %s" % (esc(w.name), esc(w.host.target), state))
        return "\n".join(lines)

    # ------------------------------------------------------------------ telegram
    def telegram_loop(self):
        offset = None
        try:
            self.tg.call("setMyCommands", commands=[{"command": c, "description": d[:256]} for c, d in COMMANDS])
        except Exception as e:
            log.warning("setMyCommands failed: %s", e)
        while True:
            beat("tg-poll")
            if self._poll_pause.is_set():
                if not self._poll_acked.is_set():
                    if offset:  # confirm what we've read, so the next copy doesn't see it again
                        try:
                            self.tg.call("getUpdates", http_timeout=15, offset=offset, timeout=0, limit=1)
                        except Exception as e:
                            log.warning("could not confirm updates before pausing: %s", e)
                    self._poll_acked.set()
                time.sleep(1)
                continue
            try:
                params = {"timeout": 25, "allowed_updates": ["message"]}
                if offset:
                    params["offset"] = offset
                updates = self.tg.call("getUpdates", http_timeout=40, **params)
            except Exception as e:
                log.warning("getUpdates failed: %s: %s", type(e).__name__, e)
                time.sleep(3)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                chat = msg.get("chat", {}).get("id")
                text = msg.get("text", "")
                if chat is None or not text.startswith("/"):
                    continue
                if chat not in self.cfg.chat_ids:
                    # Unknown chat: only reveal its own id, to help first-time setup.
                    if text.startswith(("/start", "/id")):
                        self.tg.send(chat, "This chat's id is <code>%d</code>. Add it to <code>chat_ids</code> "
                                           "in the sysbot config and restart the bot." % chat)
                    log.info("ignored message from unauthorized chat %s", chat)
                    continue
                log.info("command from chat %s: %s", chat, text[:60])
                try:
                    reply = self.handle(text)
                except Exception as e:
                    log.exception("command failed")
                    reply = "Error: %s" % esc(e)
                if reply:
                    self.tg.send(chat, reply)

    # ------------------------------------------------------------------ lifecycle
    def _start_workers(self):
        for w in self.workers:
            beat(w.heartbeat)
            threading.Thread(target=guarded(w.heartbeat, w.loop), daemon=True, name=w.heartbeat).start()
        deadline = time.time() + max(w.host["ssh_timeout"] for w in self.workers) + 5
        for w in self.workers:
            w.first_done.wait(max(0.1, deadline - time.time()))

    def _limits(self):
        limits = {"tg-poll": 300, "tg-sender": 900}
        for w in self.workers:
            limits[w.heartbeat] = w.stale_after
        return limits

    def _on_term(self, signum, frame):
        name = signal.Signals(signum).name
        if self.handed_over or self.state.handing_over.exists():
            log.info("stopping after handover")
            sd_notify("STOPPING=1")
            os._exit(0)
        if self.state.pause.exists():
            why = "paused on purpose (%s exists, so the guardian won't restart it)" % self.state.pause
        else:
            try:
                r = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True,
                                   timeout=3).stdout.strip()
            except Exception:
                r = ""
            why = ("this machine is shutting down or rebooting" if r == "stopping" else
                   "got %s (systemctl stop / kill); if the guardian is installed it restarts within ~1 min" % name)
        log.warning("received %s: %s", name, why)
        sd_notify("STOPPING=1")
        if LAST_WORDS[0]:
            LAST_WORDS[0]("warn", "🛑 <b>sysbot stopping</b>: %s." % esc(why))
        os._exit(0)

    def run(self):
        if not self.cfg.token:
            log.error("no Telegram token: set [telegram] token in the config or SYSBOT_TELEGRAM_TOKEN")
            sys.exit(EX_CONFIG)
        if not self.state.acquire_lock():
            log.error("another sysbot instance holds %s; exiting", self.state.lock)
            sys.exit(EX_TEMPFAIL)
        if not self.cfg.chat_ids:
            log.warning("no chat_ids configured: send /start to the bot to learn your chat id")
        chats = self.cfg.chat_ids
        LAST_WORDS[0] = lambda level, text: self.tg.send_now(chats, "%s %s" % (LEVEL_ICON[level], text))
        signal.signal(signal.SIGTERM, self._on_term)
        signal.signal(signal.SIGINT, self._on_term)

        prev_state, exit_rec = self.state.read(), self.state.take_exit()
        beat("tg-poll")
        threading.Thread(target=guarded("tg-poll", self.telegram_loop), daemon=True, name="tg-poll").start()
        self._start_workers()
        sd_notify("READY=1")
        log.info("sysbot %s running: %d host(s)", __version__, len(self.workers))
        if chats:
            level, msg = comeback_message(prev_state, exit_rec, self.boots(),
                                          [w.name for w in self.workers if w.snap is None], self.hosts_desc())
            self._notify(level, msg)
        self.state.write(self.boots())
        threading.Thread(target=guarded("watchdog", lambda: watchdog_loop(self._limits)), daemon=True,
                         name="watchdog").start()
        while True:
            time.sleep(3600)

    def run_dry(self):
        """Monitor without Telegram; alerts go to stdout."""
        self._start_workers()
        print("dry run: watching %s; alerts print here. Ctrl-C to stop.\n" % strip_html(self.hosts_desc()),
              flush=True)
        while True:
            time.sleep(3600)

    def query(self, text, gap=3.0):
        """One-shot: two collections per host (for CPU deltas), then answer a command as plain text."""
        self.quiet = True
        def twice(w):
            w.poll_once()
            time.sleep(gap)
            w.poll_once()
        threads = [threading.Thread(target=twice, args=(w,)) for w in self.workers]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return strip_html(self.handle(text) or "")


__all__ = ["Bot", "HEARTBEATS"]
