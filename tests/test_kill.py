import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from helpers import BOOT, GiB, gpu, host, proc, raw

from sysbot import kill, killer
from sysbot.bot import Bot
from sysbot.config import parse
from sysbot.host import Collector, SudoError
from sysbot.snapshot import Snapshot

SLEEP = "import time; print('up', flush=True); time.sleep(60)"
STUBBORN = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); time.sleep(60)"


class RealProcessTests(unittest.TestCase):
    """Signals only processes these tests start."""

    def spawn(self, code):
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        p.stdout.readline()
        return p, killer.stat_of(p.pid)[1]

    def run_killer(self, p, start, sig="TERM", wait=5):
        """Through the same path the bot uses for the local host."""
        return Collector(host()).kill([(p.pid, start)], sig, wait)[p.pid]

    def test_term_ends_it(self):
        p, start = self.spawn(SLEEP)
        self.assertEqual(self.run_killer(p, start), "exited")
        self.assertEqual(p.wait(), -signal.SIGTERM)

    def test_stubborn_needs_kill(self):
        p, start = self.spawn(STUBBORN)
        self.assertEqual(self.run_killer(p, start, wait=0.5), "alive")
        self.assertEqual(self.run_killer(p, start, "KILL"), "exited")

    def test_reused_pid_is_left_alone(self):
        p, start = self.spawn(SLEEP)
        self.assertEqual(self.run_killer(p, start - 1), "changed")
        self.assertIsNone(p.poll())

    def test_gone_and_group_pids(self):
        p, start = self.spawn(SLEEP)
        p.kill()
        p.wait()
        self.assertEqual(killer.send(p.pid, start, signal.SIGTERM), "gone")
        for bad in (1, 0, -1, -p.pid):
            self.assertEqual(killer.send(bad, 0, signal.SIGTERM), "refused")

    def test_sudo_command_line(self):
        ok = subprocess.CompletedProcess([], 0, b'{"results": {"5": "exited"}}', b"")
        remote = parse({"host": [{"name": "r", "ssh": "r"}]}, env={}).hosts[0]
        for h, owner, want in ((host(), "bob", "bob"), (remote, "bob", "bob"), (remote, "1001", "'#1001'")):
            with mock.patch("sysbot.host.subprocess.run", return_value=ok) as run:
                Collector(h).kill([(5, 1)], "TERM", owner=owner)
            cmd = run.call_args[0][0]
            i = cmd.index("sudo")
            self.assertEqual(cmd[i:i + 4], ["sudo", "-n", "-u", want])
            self.assertEqual(i == 0, h.local)

    def test_request_survives_the_remote_shell(self):
        p, start = self.spawn(SLEEP)
        c = Collector(host())
        c.host = parse({"host": [{"name": "r", "ssh": "r"}]}, env={}).hosts[0]
        # Stand in for ssh, which joins its arguments and gives them to a shell.
        c.prefix = [sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.call(' '.join(sys.argv[1:]), "
                                          "shell=True))"]
        self.assertEqual(c.kill([(p.pid, start)], "TERM", 5), {p.pid: "exited"})


def snapshot(me="alice"):
    r = raw(ts=BOOT + 1000, gpus=[gpu(procs=[(100, 4 * GiB)])], procs=[
        proc(100, "train", ppid=50, cmd="python3 train.py", start=7),
        proc(101, "worker", ppid=100, start=8), proc(102, "worker", ppid=101, start=9),
        proc(200, "sshd"), proc(201, "postgres", user="bob"), proc(202, "kworker", ppid=2),
        proc(300, "api", cgroup="/system.slice/api.service")])
    r["me"] = me
    return r


class RuleTests(unittest.TestCase):
    def test_refusals(self):
        s = Snapshot(snapshot(), label="h1")
        for pid, why in [(200, "system process"), (202, "kernel thread"), (9, "no longer")]:
            self.assertIn(why, kill.refusal(s, pid))
        self.assertIsNone(kill.refusal(s, 100))
        self.assertIn("the bot itself", kill.refusal(s, 100, own={100}))
        self.assertEqual((kill.sudo_owner(s, 100), kill.sudo_owner(s, 201)), (None, "bob"))
        self.assertIsNone(kill.sudo_owner(Snapshot(snapshot("root"), label="h1"), 201))

    def test_leftovers_are_named_when_the_parent_is_gone(self):
        out = kill.render_results("h1", 100, "x", {100: "exited", 101: "alive"}, tree=True, force=False)
        self.assertIn("/kill 101 h1 force", out)
        self.assertNotIn("/kill 100", out)


class Stub:
    def __init__(self, r):
        self.raw, self.calls, self.error = r, [], None

    def collect(self):
        return json.loads(json.dumps(self.raw))

    def kill(self, targets, sig, wait=10, owner=None):
        self.calls.append((targets, sig) + ((owner,) if owner else ()))
        if self.error:
            raise self.error
        return {p: "exited" for p, _ in targets}


class Tg:
    def __init__(self):
        self.sent = []

    def send(self, chat, text):
        self.sent.append(text)


class CommandTests(unittest.TestCase):
    def make(self, allow=True, dry=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = parse({"telegram": {"token": "x", "chat_ids": [7]}, "state_dir": tmp.name,
                     "defaults": {"allow_kill": allow}, "host": [{"name": "h1", "ssh": "h1"},
                                                                 {"name": "h2", "ssh": "h2"}]}, env={})
        other = raw(procs=[proc(300, "api")])
        self.stubs = {"h1": Stub(snapshot()), "h2": Stub(other)}
        self.tg = Tg()
        bot = Bot(cfg, dry_run=dry, telegram=self.tg, collectors=self.stubs)
        bot.quiet = True
        for w in bot.workers:
            w.poll_once()
        return bot

    def join(self):
        for t in threading.enumerate():
            if t.name == "kill":
                t.join(5)

    def test_off_by_default(self):
        self.assertFalse(host()["allow_kill"])
        self.assertIn("allow_kill = true", self.make(allow=False).handle("/kill 100 h1"))

    def test_preview_then_confirm(self):
        bot = self.make()
        out = bot.handle("/kill 100")            # only on h1, so no host is needed
        self.assertIn("train.py", out)
        self.assertIn("4.0G VRAM", out)
        self.assertIn("2 descendant(s)", out)
        self.assertIn("<code>/kill 100 h1 confirm</code>", out)
        self.assertEqual(self.stubs["h1"].calls, [])
        bot.handle("/kill 100 h1 confirm")
        self.join()
        self.assertEqual(self.stubs["h1"].calls, [([(100, 7)], "TERM")])
        self.assertIn("✅ <b>[h1]</b> kill 100", self.tg.sent[-1])
        self.assertIn("Nothing to confirm", bot.handle("/kill 100 h1 confirm"))   # one use only

    def test_tree_and_force(self):
        bot = self.make()
        self.assertIn("/kill 100 h1 tree force confirm", bot.handle("/kill 100 tree force"))
        bot.handle("/kill 100 h1 tree force confirm")
        self.join()
        self.assertEqual(self.stubs["h1"].calls, [([(100, 7), (101, 8), (102, 9)], "KILL")])

    def test_confirm_must_match_and_be_fresh(self):
        bot = self.make()
        bot.handle("/kill 100 h1")
        for other in ("/kill 100 h1 force confirm", "/kill 101 h1 confirm", "/kill 100 h2 confirm",
                      "/kill 100 confirm"):
            self.assertIn("Nothing to confirm", bot.handle(other))
        bot._pending_kill["expires"] = time.time() - 1
        self.assertIn("Nothing to confirm", bot.handle("/kill 100 h1 confirm"))
        self.assertEqual(self.stubs["h1"].calls, [])

    def test_refused_and_ambiguous(self):
        bot = self.make()
        self.assertIn("Not killing 200", bot.handle("/kill 200"))
        self.assertIsNone(bot._pending_kill)
        self.assertIn("Name the host", bot.handle("/kill 300"))
        self.assertIn("may restart it", bot.handle("/kill 300 h1"))
        self.assertIn("not found", bot.handle("/kill -1"))

    def test_list_shows_only_killable(self):
        out = self.make().handle("/kill h1")
        self.assertIn("/kill 100 h1", out)
        self.assertNotIn("/kill 200", out)

    def test_no_answer_is_reported_as_unknown(self):
        bot = self.make()
        self.stubs["h1"].error = subprocess.TimeoutExpired("ssh", 40)
        bot.handle("/kill 100 h1")
        bot.handle("/kill 100 h1 confirm")
        self.join()
        self.assertIn("may or may not have ended", self.tg.sent[-1])

    def test_other_accounts_go_through_sudo(self):
        bot = self.make()
        self.assertIn("Belongs to bob, not to the bot's account (alice): this uses sudo", bot.handle("/kill 201"))
        bot.handle("/kill 201 h1 confirm")
        self.join()
        self.assertEqual(self.stubs["h1"].calls, [([(201, 0)], "TERM", "bob")])
        self.stubs["h1"].error = SudoError("sudo: a password is required")
        bot.handle("/kill 201")
        bot.handle("/kill 201 h1 confirm")
        self.join()
        self.assertIn("not sent: sudo refused", self.tg.sent[-1])
        self.assertIn("needs passwordless sudo", self.tg.sent[-1])

    def test_mixed_tree_runs_once_per_owner(self):
        r = snapshot()
        r["procs"][1]["user"] = "bob"
        bot = self.make()
        self.stubs["h1"].raw = r
        bot.workers[0].poll_once()
        bot.handle("/kill 100 tree")
        bot.handle("/kill 100 h1 tree confirm")
        self.join()
        self.assertEqual(self.stubs["h1"].calls, [([(100, 7), (102, 9)], "TERM"), ([(101, 8)], "TERM", "bob")])

    def gpu_bot(self):
        r = snapshot()
        r["procs"].append(dict(proc(110, "infer", start=5), user="bob"))
        r["gpus"] = [gpu(mem_used=9 * GiB, procs=[(100, 4 * GiB), (110, 2 * GiB)]),
                     gpu(1, mem_used=3 * GiB, procs=[(100, 1 * GiB), (200, GiB), (999, GiB)])]
        bot = self.make()
        bot.vram_settle_secs = 0
        self.stubs["h1"].raw = r
        bot.workers[0].poll_once()
        return bot, r

    def test_kill_all_gpu(self):
        bot, r = self.gpu_bot()
        out = bot.handle("/kill gpu")
        self.assertIn("2 GPU process(es) and 2 descendant(s), holding 7.0G of the 12.0G", out)
        self.assertIn("PID 200 (sshd) is a system process", out)      # left alone, and said so
        self.assertIn("PID 999 is not visible", out)
        self.assertIn("processes of bob: this uses sudo", out)
        self.assertIn("<code>/kill gpu h1 confirm</code>", out)
        self.assertEqual(self.stubs["h1"].calls, [])
        r["gpus"] = [gpu(mem_used=GiB, procs=[(120, GiB)]), gpu(1, mem_used=0)]   # 120 came up afterwards
        bot.handle("/kill gpu h1 confirm")
        self.join()
        self.assertEqual(self.stubs["h1"].calls, [([(100, 7), (101, 8), (102, 9)], "TERM"),
                                                  ([(110, 5)], "TERM", "bob")])
        done = self.tg.sent[-1]
        self.assertIn("GPU0 VRAM: 9.0G → <b>1.0G</b>", done)
        self.assertIn("probably restarted: <code>120</code>", done)

    def test_kill_all_gpu_needs_its_own_confirm(self):
        bot, _ = self.gpu_bot()
        bot.handle("/kill 100 h1")
        self.assertIn("Nothing to confirm", bot.handle("/kill gpu h1 confirm"))
        bot.handle("/kill gpu h1")
        self.assertIn("Nothing to confirm", bot.handle("/kill gpu h1 force confirm"))
        self.assertIn("either a PID", bot.handle("/kill gpu 100 h1"))
        self.assertIn("No GPU processes on h2", bot.handle("/kill gpu h2"))
        self.assertEqual(self.stubs["h1"].calls, [])

    def test_kill_all_gpu_suggests_force(self):
        out = kill.render_results("h1", "gpu", "all GPU processes", {100: "alive"}, tree=True, force=False)
        self.assertIn("/kill gpu h1 force", out)

    def test_kill_all_gpu_names_one_host_at_a_time(self):
        bot, r = self.gpu_bot()
        self.stubs["h2"].raw = r
        bot.workers[1].poll_once()
        out = bot.handle("/kill gpu")
        self.assertIn("/kill gpu h1", out)
        self.assertIn("/kill gpu h2", out)
        self.assertIsNone(bot._pending_kill)

    def test_query_mode_cannot_kill(self):
        bot = self.make(dry=True)
        bot.handle("/kill 100 h1")
        self.assertIn("Only the running bot", bot.handle("/kill 100 h1 confirm"))

    def test_the_bot_itself_is_refused(self):
        s = Snapshot(raw(procs=[proc(os.getpid(), "python3")]), label="h1")
        self.assertIsNotNone(kill.refusal(s, os.getpid(), {os.getpid()}))


if __name__ == "__main__":
    unittest.main()
