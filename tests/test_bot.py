import tempfile
import threading
import unittest
from pathlib import Path

from helpers import BOOT, GiB, gpu, proc, raw

from sysbot.bot import COMMANDS, Bot
from sysbot.config import parse
from sysbot.lifecycle import State, comeback_message


class FakeCollector:
    def __init__(self, raws):
        self.raws = list(raws)

    def collect(self):
        if not self.raws:
            raise RuntimeError("ssh: connect to host timed out")
        return self.raws.pop(0)


def make_bot(tmp, n_hosts=2, fail=()):
    cfg = parse({"host": [{"name": "h%d" % i, "ssh": "h%d" % i} for i in range(1, n_hosts + 1)],
                 "state_dir": tmp}, env={})
    collectors = {}
    for i in range(1, n_hosts + 1):
        name = "h%d" % i
        procs = [proc(100, "train", rss=8 * GiB, cmd="python3 train.py")]
        collectors[name] = FakeCollector([] if name in fail else
                                         [raw(ts=BOOT + 1000, procs=procs, gpus=[gpu(procs=[(100, 4 * GiB)])]),
                                          raw(ts=BOOT + 1015, procs=procs, gpus=[gpu(procs=[(100, 4 * GiB)])])])
    bot = Bot(cfg, dry_run=True, collectors=collectors)
    bot.quiet = True
    for w in bot.workers:
        w.poll_once()
        w.poll_once()
    return bot


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_status_overview_and_single_host(self):
        bot = make_bot(self.tmp.name)
        overview = bot.handle("/status")
        self.assertIn("<b>h1</b>", overview)
        self.assertIn("<b>h2</b>", overview)
        single = bot.handle("/status h2")
        self.assertIn("RAM", single)
        self.assertNotIn("<b>h1</b>", single)

    def test_cpu_command(self):
        bot = make_bot(self.tmp.name)
        out = bot.handle("/cpu h1")
        self.assertIn("<b>h1</b>", out)
        self.assertIn("CPU", out)
        self.assertIn("cpu", [c for c, _ in COMMANDS])

    def test_unknown_host_is_reported(self):
        bot = make_bot(self.tmp.name)
        self.assertIn("Unknown host or argument 'nope'", bot.handle("/top nope"))

    def test_bot_username_suffix_and_case(self):
        bot = make_bot(self.tmp.name)
        self.assertIn("Top CPU", bot.handle("/TOP@MyBot H1 3"))

    def test_proc_searches_all_hosts(self):
        bot = make_bot(self.tmp.name)
        out = bot.handle("/proc 100")
        self.assertEqual(out.count("python3 train.py"), 2)  # found on both hosts
        self.assertIn("not found", bot.handle("/proc 4242"))

    def test_unreachable_host_does_not_break_commands(self):
        bot = make_bot(self.tmp.name, fail={"h2"})
        out = bot.handle("/gpu")
        self.assertIn("GPU0", out)
        self.assertIn("h2", out)
        self.assertIn("no data yet", out)
        self.assertIn("🔴", bot.handle("/hosts"))

    def test_mute_one_host(self):
        bot = make_bot(self.tmp.name)
        bot.handle("/mute h1 30")
        self.assertGreater(bot.by_name["h1"].monitor.muted_until, 0)
        self.assertEqual(bot.by_name["h2"].monitor.muted_until, 0)

    def test_config_needs_a_host_when_several(self):
        bot = make_bot(self.tmp.name)
        self.assertIn("Usage", bot.handle("/config"))
        self.assertIn("poll_secs", bot.handle("/config h1"))

    def test_help_lists_hosts(self):
        bot = make_bot(self.tmp.name)
        self.assertIn("h1, h2", bot.handle("/help"))


class LifecycleTests(unittest.TestCase):
    def test_first_start(self):
        level, msg = comeback_message(None, None, {"h1": BOOT}, [], "h1")
        self.assertEqual(level, "info")
        self.assertIn("sysbot started", msg)

    def test_previous_run_killed(self):
        prev = {"alive": 1000.0, "hosts": {"h1": BOOT}}
        level, msg = comeback_message(prev, {"ts": 1005.0, "result": "signal", "code": "killed", "status": "KILL"},
                                      {"h1": BOOT}, [], "h1", now=1100)
        self.assertEqual(level, "warn")
        self.assertIn("killed by signal KILL", msg)
        self.assertIn("Offline 1m", msg)

    def test_host_rebooted_while_offline(self):
        prev = {"alive": 1000.0, "hosts": {"h1": BOOT, "h2": BOOT}}
        level, msg = comeback_message(prev, None, {"h1": BOOT, "h2": BOOT + 5000}, ["h3"], "h1, h2, h3", now=1100)
        self.assertEqual(level, "crit")
        self.assertIn("[h2]</b> rebooted", msg)
        self.assertIn("[h3]</b> is not answering", msg)
        self.assertNotIn("[h1]</b> rebooted", msg)

    def test_exit_record_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            st = State(d)
            st.record_exit({"SERVICE_RESULT": "watchdog", "EXIT_CODE": "killed", "EXIT_STATUS": "ABRT"})
            rec = st.take_exit()
            self.assertEqual(rec["result"], "watchdog")
            self.assertIsNone(st.take_exit())  # consumed

    def test_concurrent_state_writes(self):
        with tempfile.TemporaryDirectory() as d:
            st = State(d)
            errors = []

            def hammer(i):
                for _ in range(50):
                    st.write({"h%d" % i: BOOT})
                    if st.read() is None:
                        errors.append(i)
            threads = [threading.Thread(target=hammer, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["state.json"])

    def test_single_instance_lock(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = State(d), State(Path(d))
            self.assertTrue(a.acquire_lock())
            self.assertFalse(b.acquire_lock())
            a.release_lock()
            self.assertTrue(b.acquire_lock())
            b.release_lock()


if __name__ == "__main__":
    unittest.main()
