import json
import subprocess
import sys
import unittest
from pathlib import Path

import helpers  # noqa: F401  (sets sys.path)

from sysbot import collector, service
from sysbot.fmt import dur, gib, split_html, strip_html
from sysbot.telegram import command_of


class FmtTests(unittest.TestCase):
    def test_units(self):
        self.assertEqual(gib(3 * 2**30), "3.0G")
        self.assertEqual(gib(512 * 2**20), "512M")
        self.assertEqual(gib(2 * 2**40), "2.0T")
        self.assertEqual(dur(59), "59s")
        self.assertEqual(dur(3720), "1h02m")
        self.assertEqual(dur(90000), "1d01h")

    def test_split_html_keeps_pre_balanced(self):
        text = "<b>x</b>\n<pre>" + "\n".join("line %d %s" % (i, "y" * 80) for i in range(300)) + "</pre>\ntail"
        chunks = split_html(text)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), 4096)
            self.assertEqual(c.count("<pre>"), c.count("</pre>"))
        self.assertEqual(sum(c.count("line ") for c in chunks), 300)

    def test_strip_html(self):
        self.assertEqual(strip_html("<b>a &amp; b</b>"), "a & b")

    def test_command_parsing(self):
        self.assertEqual(command_of("/Top@MyBot gpu-1 5"), ("/top", ["gpu-1", "5"]))
        self.assertEqual(command_of("hello"), (None, []))


class RedactionTests(unittest.TestCase):
    def test_secrets_are_masked(self):
        cases = {
            "app --api-key sk-12345 --port 80": "app --api-key *** --port 80",
            "app --token=abc123": "app --token=***",
            "env HF_TOKEN=hf_xyz python3 x.py": "env HF_TOKEN=*** python3 x.py",
            "psql postgres://bob:hunter2@db:5432/x": "psql postgres://bob:***@db:5432/x",
            "mysql --password secret -u root": "mysql --password *** -u root",
            "python3 train.py --lr 3e-4 --tokenizer-path /m": "python3 train.py --lr 3e-4 --tokenizer-path /m",
            "app --hf-token abc --max-tokens 512": "app --hf-token *** --max-tokens 512",
            "env TOKENIZERS_PARALLELISM=false AWS_SECRET_ACCESS_KEY=x": "env TOKENIZERS_PARALLELISM=false "
                                                                       "AWS_SECRET_ACCESS_KEY=***",
        }
        for cmd, want in cases.items():
            with self.subTest(cmd=cmd):
                self.assertEqual(collector.redact(cmd), want)


@unittest.skipUnless(sys.platform.startswith("linux"), "collector needs /proc")
class CollectorTests(unittest.TestCase):
    def test_collector_runs_from_stdin_and_emits_snapshot(self):
        script = Path(collector.__file__).read_bytes()
        out = subprocess.run([sys.executable, "-"], input=script, capture_output=True, check=True, timeout=60)
        snap = json.loads(out.stdout)
        for key in ("ts", "host", "boot_time", "cpu", "mem", "disks", "gpus", "procs", "oom_kill", "logins"):
            self.assertIn(key, snap)
        self.assertGreater(len(snap["procs"]), 0)
        self.assertNotIn(snap["self_pids"][0], [p["pid"] for p in snap["procs"]])
        p = snap["procs"][0]
        for key in ("pid", "ppid", "comm", "user", "cpu_ticks", "start_ticks", "rss", "cmd", "cgroup"):
            self.assertIn(key, p)


class ServiceTests(unittest.TestCase):
    def test_unit_file(self):
        unit = service.unit_text(Path("/etc/sysbot/config.toml"))
        for want in ("Type=notify", "WatchdogSec=60", "Restart=always", "RestartPreventExitStatus=78",
                     "StartLimitIntervalSec=0", "-m sysbot -c /etc/sysbot/config.toml run", "record-exit"):
            self.assertIn(want, unit)

    def test_cron_lines_are_tagged(self):
        lines = service.cron_lines(Path("/c.toml"))
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(service.CRON_TAG in ln and " guardian " in ln for ln in lines))


if __name__ == "__main__":
    unittest.main()


class SenderTests(unittest.TestCase):
    def _tg(self, failures):
        from sysbot.telegram import Telegram

        class Conn:
            def __init__(self):
                self.sent, self.left = [], failures

            def call(self, method, params, **kw):
                if self.left:
                    self.left -= 1
                    raise OSError("network unreachable")
                self.sent.append(params["text"])

        tg = Telegram.__new__(Telegram)   # no background thread
        tg.send_conn = Conn()
        return tg

    def test_waits_out_a_long_outage_and_marks_late_delivery(self):
        tg = self._tg(failures=12)
        now = [1000.0]
        sleeps = []

        def sleep(s):
            sleeps.append(s)
            now[0] += s
        self.assertTrue(tg._deliver(1, "<b>host rebooted</b>", 1000.0, sleep=sleep, clock=lambda: now[0]))
        self.assertEqual(sleeps[:5], [5, 10, 20, 40, 60])
        self.assertTrue(tg.send_conn.sent[0].startswith("⏳ <i>raised "))
        self.assertIn("<b>host rebooted</b>", tg.send_conn.sent[0])

    def test_prompt_delivery_has_no_note(self):
        tg = self._tg(failures=1)
        tg._deliver(1, "hi", 1000.0, sleep=lambda s: None, clock=lambda: 1005.0)
        self.assertEqual(tg.send_conn.sent, ["hi"])

    def test_gives_up_after_a_day(self):
        tg = self._tg(failures=10**6)
        now = [0.0]

        def sleep(s):
            now[0] += s
        self.assertFalse(tg._deliver(1, "x", 0.0, sleep=sleep, clock=lambda: now[0]))
