import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from helpers import BOOT, raw

from sysbot import handover, service
from sysbot.bot import Bot
from sysbot.config import parse
from sysbot.lifecycle import State, comeback_message

TOKEN = "123:secret"


def cfg_for(tmp, hosts=("here", "there"), token=TOKEN, chats=(7,)):
    tables = [{"name": n, "ssh": "local" if n == "here" else n} for n in hosts]
    return parse({"telegram": {"token": token, "chat_ids": list(chats)}, "host": tables, "state_dir": tmp}, env={})


def info(**kw):
    d = {"version": "1.2.0", "config": "/c.toml", "token_sha": handover.token_hash(TOKEN), "chat_ids": [7],
         "hosts": ["here", "there"], "service_active": False, "telegram": "ok"}
    d.update(kw)
    return d


def runner(answers):
    """Fake run_remote: answers maps sysbot subcommand -> (rc, stdout, stderr). Records calls."""
    calls = []

    def run(host, *args, data=None, timeout=60):
        calls.append((host.name, args, data))
        return answers[args[0]]
    run.calls = calls
    return run


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = cfg_for(self.tmp.name)
        self.there = self.cfg.host("there")

    def check(self, rc=0, out="", err=""):
        return handover.preflight(self.there, self.cfg, "here", run=runner({"handover-check": (rc, out, err)}))

    def test_ready(self):
        ok, lines = self.check(out="noise\n" + json.dumps(info()))
        self.assertTrue(ok, lines)
        self.assertIn("✓ Same bot token, no copy running there, Telegram reachable.", "\n".join(lines))

    def test_not_installed(self):
        ok, lines = self.check(rc=127, err="sysbot is not installed")
        self.assertFalse(ok)
        self.assertIn("not installed on there", lines[0])

    def test_too_old(self):
        ok, lines = self.check(rc=2, err="sysbot: error: argument COMMAND: invalid choice: 'handover-check'")
        self.assertFalse(ok)
        self.assertIn("older than 1.2", lines[0])

    def test_blockers(self):
        for kw, bad, good in [({"token_sha": "x"}, "different bot token", "same bot token"),
                              ({"service_active": True}, "already running", "no copy running there"),
                              ({"telegram": "OSError: timed out"}, "cannot reach Telegram", "Telegram reachable")]:
            ok, lines = self.check(out=json.dumps(info(**kw)))
            text = "\n".join(lines)
            self.assertFalse(ok, kw)
            self.assertIn("✗ ", text)
            self.assertIn(bad, text)
            ticked = [ln for ln in lines if ln.startswith("✓")]
            self.assertEqual(len(ticked), 1)
            self.assertNotIn(good.lower(), ticked[0].lower())   # a failed check is never also ticked

    def test_warnings_do_not_block(self):
        ok, lines = self.check(out=json.dumps(info(hosts=["there", "extra"], chat_ids=[8])))
        text = "\n".join(lines)
        self.assertTrue(ok)
        self.assertIn("chat_ids differ", text)
        self.assertIn("stop watching: here", text)
        self.assertIn("also watch: extra", text)
        self.assertIn("here is not in its config", text)

    def test_local_target_is_refused(self):
        ok, lines = handover.preflight(self.cfg.host("here"), self.cfg, "here", run=None)
        self.assertFalse(ok)


class RemoteCommandTests(unittest.TestCase):
    """Run the command line that would be sent over ssh through a real local shell."""

    def inner(self, host, *args):
        argv = handover.remote_argv(host, *args)
        self.assertEqual(argv[0], "ssh")
        return argv[-1]

    def test_custom_command_gets_arguments(self):
        cfg = parse({"host": [{"name": "x", "ssh": "x", "sysbot_cmd": "echo got"}]}, env={})
        out = subprocess.run(["sh", "-c", self.inner(cfg.hosts[0], "handover-check", "a b")],
                             capture_output=True, text=True).stdout
        self.assertEqual(out.strip(), "got handover-check a b")

    def test_auto_finds_the_git_checkout(self):
        cfg = parse({"host": [{"name": "x", "ssh": "x"}]}, env={})
        with tempfile.TemporaryDirectory() as home:
            pkg = Path(home, ".local/share/sysbot/src/sysbot")
            pkg.mkdir(parents=True)
            (pkg / "__init__.py").write_text("")
            (pkg / "__main__.py").write_text("import sys; print('ran', *sys.argv[1:])")
            env = {"HOME": home, "PATH": "/usr/bin:/bin"}
            p = subprocess.run(["sh", "-c", self.inner(cfg.hosts[0], "handover-check")], capture_output=True,
                               text=True, env=env)
            self.assertEqual(p.stdout.strip(), "ran handover-check")
            Path(pkg, "__main__.py").unlink()
            (pkg.parent).rename(Path(home, "gone"))
            p = subprocess.run(["sh", "-c", self.inner(cfg.hosts[0], "x")], capture_output=True, text=True, env=env)
            self.assertEqual(p.returncode, handover.NOT_INSTALLED)


class SafetyTests(unittest.TestCase):
    def test_tests_cannot_touch_systemd(self):
        with self.assertRaises(AssertionError):
            service.systemctl("is-active", "sysbot.service")

    def test_main_pid_check(self):
        ok = subprocess.CompletedProcess([], 0, "4242\n", "")
        with mock.patch.object(service, "systemctl", return_value=ok):
            self.assertTrue(handover.is_service_main_pid(4242))
            self.assertFalse(handover.is_service_main_pid(1))


class ReceiveTests(unittest.TestCase):
    def test_adopts_state_and_starts(self):
        with tempfile.TemporaryDirectory() as d:
            cfg, st = cfg_for(d), State(d)
            installs = []
            with mock.patch.object(service, "systemctl",
                                   return_value=subprocess.CompletedProcess([], 0, "active\n", "")):
                res = handover.receive(cfg, st, json.dumps({"from": "here", "to": "there", "state": {
                    "alive": BOOT, "pid": 1, "hosts": {"here": BOOT}}}),
                    install=lambda *a, **k: installs.append(k) or 0, uninstall=lambda **k: 0)
            self.assertTrue(res["ok"], res)
            self.assertEqual(installs, [{"guardian": True, "start": True, "out": mock.ANY}])
            self.assertEqual(st.read()["hosts"], {"here": BOOT})
            ex = st.take_exit()
            self.assertEqual((ex["result"], ex["code"], ex["status"]), ("handover", "here", "there"))

    def test_rolls_back_if_service_never_starts(self):
        with tempfile.TemporaryDirectory() as d:
            removed = []
            with mock.patch.object(service, "systemctl",
                                   return_value=subprocess.CompletedProcess([], 3, "failed\n", "")):
                res = handover.receive(cfg_for(d), State(d), json.dumps({"state": {"alive": 1}}),
                                       install=lambda *a, **k: 0, uninstall=lambda **k: removed.append(1), wait=0)
            self.assertFalse(res["ok"])
            self.assertEqual(removed, [1])

    def test_bad_request(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(handover.receive(cfg_for(d), State(d), "{}")["ok"])

    def test_moved_notice(self):
        level, msg = comeback_message({"alive": BOOT, "hosts": {}}, {"ts": BOOT, "result": "handover",
                                                                   "code": "here", "status": "there"},
                                      {}, [], "<b>here, there</b>", now=BOOT + 40)
        self.assertEqual(level, "info")
        self.assertIn("sysbot moved</b> from <b>here</b> to <b>there</b> (offline 40s)", msg)
        self.assertNotIn("sysbot back", msg)


class FakeTg:
    def __init__(self):
        self.sent, self.now = [], []

    def send(self, chat, text):
        self.sent.append(text)

    def send_now(self, chats, text):
        self.now.append(text)

    def call(self, *a, **k):
        return []


class CollectorStub:
    def collect(self):
        return raw()


class BotHandoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tg = FakeTg()
        self.bot = Bot(cfg_for(self.tmp.name), telegram=self.tg,
                       collectors={"here": CollectorStub(), "there": CollectorStub()})
        self.bot.quiet = True
        for w in self.bot.workers:
            w.poll_once()
        self.exited = []
        self.bot._exit = self.exited.append
        patcher = mock.patch.object(handover, "is_service_main_pid", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Stand in for telegram_loop: confirm as soon as polling is paused.
        threading.Thread(target=lambda: (self.bot._poll_pause.wait(5), self.bot._poll_acked.set()),
                         daemon=True).start()

    def run_handover(self, receive_answer):
        self.bot.remote_run = runner({"handover-check": (0, json.dumps(info()), ""),
                                      "handover-receive": receive_answer})
        self.assertIn("The bot runs on <b>here</b>", self.bot.handle("/handover"))
        self.assertIn("Send /handover there first", self.bot.handle("/handover there confirm"))
        self.assertIn("Send /handover there confirm", self.bot.handle("/handover there"))
        self.assertIn("Moving the bot to <b>there</b>", self.bot.handle("/handover there confirm"))
        for t in threading.enumerate():
            if t.name == "handover":
                t.join(10)
        return self.bot.remote_run.calls

    def test_success_retires_this_copy(self):
        calls = self.run_handover((0, json.dumps({"ok": True}), ""))
        sent = json.loads(calls[-1][2])
        self.assertEqual((sent["from"], sent["to"]), ("here", "there"))
        self.assertEqual(set(sent["state"]["hosts"]), {"here", "there"})
        self.assertTrue(self.bot.handed_over)
        self.assertTrue(self.bot._poll_pause.is_set())
        self.assertIn("is now a standby", self.tg.now[-1])
        self.assertEqual(self.exited, [0])     # not under systemd in tests: exit directly

    def test_failure_keeps_running(self):
        self.bot.quiet = False
        self.run_handover((0, json.dumps({"ok": False, "error": "the service did not become active"}), ""))
        self.assertFalse(self.bot.handed_over)
        self.assertFalse(self.bot._poll_pause.is_set())
        self.assertFalse(self.bot.quiet)
        self.assertEqual(self.exited, [])
        self.assertIn("Handover to there failed", self.tg.sent[-1])
        self.assertIn("did not become active", self.tg.sent[-1])
        self.assertTrue(self.bot._handover_busy.acquire(blocking=False))   # released for a retry

    def test_query_mode_cannot_confirm(self):
        bot = Bot(cfg_for(self.tmp.name), dry_run=True)
        bot.remote_run = runner({"handover-check": (0, json.dumps(info()), "")})
        bot.handle("/handover there")
        self.assertIn("Only the running bot", bot.handle("/handover there confirm"))


if __name__ == "__main__":
    unittest.main()


def active(state="active"):
    return mock.patch.object(service, "systemctl",
                             return_value=subprocess.CompletedProcess([], 0, state + "\n", ""))


class PullTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = cfg_for(self.tmp.name)
        self.state = State(self.tmp.name)

    def test_preflight_suggests_takeover_when_ssh_fails(self):
        ok, lines = handover.preflight(self.cfg.host("there"), self.cfg, "here",
                                       run=runner({"handover-check": (255, "", "ssh: connect to host x: timed out")}))
        self.assertFalse(ok)
        self.assertIn("run `sysbot takeover` on there", "\n".join(lines))

    def test_release_stops_quietly_and_returns_state(self):
        self.state.write({"here": BOOT})
        seen = []

        def uninstall(out):
            seen.append(self.state.handing_over.read_text())   # the bot sees this while it is stopped
        with active():
            res = handover.release(self.cfg, self.state, handover.token_hash(TOKEN), "there", uninstall=uninstall)
        self.assertTrue(res["ok"], res)
        self.assertEqual(seen, ["there"])
        self.assertFalse(self.state.handing_over.exists())
        self.assertEqual(res["from"], "here")
        self.assertEqual(res["state"]["hosts"], {"here": BOOT})

    def test_release_refuses_other_token_or_idle(self):
        with active():
            self.assertFalse(handover.release(self.cfg, self.state, "nope", "there")["ok"])
        with active("inactive"):
            res = handover.release(self.cfg, self.state, handover.token_hash(TOKEN), "there")
        self.assertIn("no sysbot service", res["error"])

    def takeover(self, receive_ok, back_ok=True, check=None):
        released = json.dumps({"ok": True, "from": "there", "state": {"alive": BOOT, "hosts": {}}})
        run = runner({"handover-check": (0, json.dumps(check or info(service_active=True)), ""),
                      "handover-release": (0, released, ""),
                      "handover-receive": (0, json.dumps({"ok": back_ok}), "")})
        got, lines = [], []

        def receive_fn(cfg, state, data):
            got.append(json.loads(data))
            return {"ok": receive_ok, "error": None if receive_ok else "boom"}
        with active("inactive"):
            rc = handover.takeover(self.cfg, self.state, run=run, out=lines.append, receive_fn=receive_fn)
        return rc, run.calls, got, "\n".join(lines)

    def test_takeover_pulls_the_bot(self):
        rc, calls, got, text = self.takeover(receive_ok=True)
        self.assertEqual(rc, 0, text)
        self.assertEqual(calls[1][1], ("handover-release", handover.token_hash(TOKEN), "here"))
        self.assertEqual((got[0]["from"], got[0]["to"]), ("there", "here"))
        self.assertIn("the bot runs on here", text)

    def test_takeover_sends_it_back_if_local_start_fails(self):
        rc, calls, got, text = self.takeover(receive_ok=False)
        self.assertEqual(rc, 1)
        back = json.loads(calls[-1][2])
        self.assertEqual((calls[-1][1][0], back["from"], back["to"]), ("handover-receive", "here", "there"))
        self.assertIn("back on there", text)

    def test_takeover_finds_nothing(self):
        rc, calls, got, text = self.takeover(receive_ok=True, check=info())
        self.assertEqual(rc, 1)
        self.assertEqual(got, [])
        self.assertIn("Found no host running this bot", text)

    def test_takeover_refuses_when_already_here(self):
        with active():
            self.assertEqual(handover.takeover(self.cfg, self.state, run=None, out=lambda m: None), 1)
