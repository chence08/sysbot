import unittest

from helpers import BOOT, raw

from sysbot.fmt import fine_bar, spark, strip_html
from sysbot.render import render_cpu, render_status
from sysbot.snapshot import Snapshot


def pair(n_cores, busy, freq=None, temp=None):
    """Two snapshots 1000 ticks apart per core; core i is busy[i] % loaded (default 0)."""
    c0 = {str(i): [0, 0] for i in range(n_cores)}
    c1 = {str(i): [1000, 1000 - 10 * busy.get(i, 0)] for i in range(n_cores)}
    used = sum(10 * busy.get(i, 0) for i in range(n_cores))
    total = 1000 * n_cores
    f1 = [used * 3 // 4, 0, used // 4, total - used, 0, 0, 0, 0]
    a = Snapshot(raw(ts=BOOT + 1000, cores=c0, fields=[0] * 8), label="h")
    r = raw(ts=BOOT + 1010, cores=c1, fields=f1, cpu_total=total, cpu_idle=total - used)
    r["cpu"]["freq"] = freq or {}
    r["cpu"]["temp"] = temp
    r["cpu"]["model"] = "Test CPU 9000"
    return Snapshot(r, a, label="h")


class CpuTests(unittest.TestCase):
    def test_per_core_percent_and_mode_split(self):
        s = pair(4, {1: 100, 2: 50})
        self.assertEqual(s.core_pct, {"0": 0.0, "1": 100.0, "2": 50.0, "3": 0.0})
        self.assertAlmostEqual(s.cpu_pct, 37.5)
        self.assertAlmostEqual(s.cpu_split["user"], 37.5 * 3 / 4)

    def test_offline_or_new_core_is_skipped(self):
        s = pair(2, {})
        s2 = Snapshot(raw(ts=BOOT + 1020, cores={"0": [2000, 1500], "5": [10, 0]}, cpu_total=10, cpu_idle=0),
                      s, label="h")
        self.assertEqual(set(s2.core_pct), {"0"})

    def test_render_bars_two_columns(self):
        s = pair(16, {3: 100, 12: 75}, freq={str(i): 3000 + i * 100 for i in range(16)},
                 temp={"c": 71.5, "sensor": "k10temp"})
        out = strip_html(render_cpu(s, [(BOOT + 990, 10.0), (BOOT + 1000, 20.0), (BOOT + 1010, 90.0)]))
        self.assertIn("Test CPU 9000", out)
        self.assertIn("16 cores  3.0-4.5 GHz  72°C", out)
        self.assertIn("  3 ████████ 100%", out)
        self.assertIn(" 12 ██████░░  75%", out)
        self.assertIn("▁▂█", out)
        self.assertIn("Busiest cores: 3 (100%), 12 (75%)", out)
        lines = out.splitlines()
        self.assertTrue(any(ln.startswith("  0 ") and " 8 " in ln for ln in lines))   # column-major
        self.assertLessEqual(max(len(ln) for ln in lines if "█" in ln or "░" in ln), 36)

    def test_many_cores_use_heatmap(self):
        s = pair(192, {i: 100 for i in range(32)})
        out = strip_html(render_cpu(s))
        self.assertIn("   0 " + "█" * 32, out)
        self.assertIn("  32 " + "▁" * 32, out)
        self.assertIn(" 160 ", out)

    def test_needs_two_samples(self):
        s = Snapshot(raw(cores={"0": [5, 1]}), label="h")
        self.assertIn("needs two samples", render_cpu(s))

    def test_status_shows_core_heatmap(self):
        self.assertIn("Cores ▁█▅▁", strip_html(render_status(pair(4, {1: 100, 2: 50}))))

    def test_bar_helpers(self):
        self.assertEqual(fine_bar(0, 4), "░░░░")
        self.assertEqual(fine_bar(100, 4), "████")
        self.assertEqual(fine_bar(50, 3), "█▌░")
        self.assertEqual(spark([0, 50, 100, None]), "▁▅█ ")
