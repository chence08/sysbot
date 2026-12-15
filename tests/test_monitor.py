import unittest

from helpers import BOOT, CLK, GiB, Recorder, disk, gpu, host, proc, raw

from sysbot.monitor import Monitor
from sysbot.snapshot import Snapshot

T0 = BOOT + 10_000


class Feed:
    """Drives a Monitor with a sequence of raw snapshots, 15 s apart."""

    def __init__(self, **opts):
        self.rec = Recorder()
        self.now = T0
        self.cfg = host("h1", **opts)
        self.mon = Monitor("h1", self.cfg, self.rec, clock=lambda: self.now)
        self.snap = None

    def step(self, **kw):
        kw.setdefault("ts", self.now)
        self.snap = Snapshot(raw(**kw), self.snap, label="h1")
        self.mon.update(self.snap)
        self.now += 15
        return self.snap


def started_ago(secs, ts=T0):
    """start_ticks for a process that started `secs` before `ts`."""
    return int((ts - secs - BOOT) * CLK)


class NewWorkloadTests(unittest.TestCase):
    def test_baseline_is_silent(self):
        f = Feed()
        f.step(procs=[proc(10, "train", rss=10 * GiB, start=started_ago(600))])
        self.assertEqual(f.rec.msgs, [])

    def test_new_heavy_process_is_announced_with_origin(self):
        f = Feed()
        f.step(procs=[proc(1, "bash")])
        p = proc(50, "train", rss=10 * GiB, start=started_ago(30, T0 + 15), cmd="python3 train.py --lr 3e-4",
                 cgroup="/system.slice/docker-" + "ab" * 32 + ".scope")
        f.step(procs=[proc(1, "bash"), p])
        self.assertEqual(f.rec.levels(), ["info"])
        self.assertIn("new workload", f.rec.text())
        self.assertIn("python3 train.py", f.rec.text())
        self.assertIn("🐳 abababababab", f.rec.text())

    def test_young_and_ignored_processes_are_not_announced(self):
        f = Feed()
        f.step(procs=[])
        f.step(procs=[proc(60, "bash", rss=10 * GiB, start=started_ago(60, T0 + 15)),
                      proc(61, "train", rss=10 * GiB, start=started_ago(5, T0 + 15))])
        self.assertEqual(f.rec.msgs, [])

    def test_same_command_is_not_reannounced_within_cooldown(self):
        f = Feed()
        f.step(procs=[])
        f.step(procs=[proc(70, "job", rss=5 * GiB, start=started_ago(30, T0 + 15), cmd="job --run 1")])
        f.step(procs=[proc(71, "job", rss=5 * GiB, start=started_ago(30, T0 + 30), cmd="job --run 2")])
        self.assertEqual(len(f.rec.msgs), 1)

    def test_info_alerts_can_be_disabled(self):
        f = Feed(info_alerts=False)
        f.step(procs=[])
        f.step(procs=[proc(80, "train", rss=10 * GiB, start=started_ago(30, T0 + 15))])
        self.assertEqual(f.rec.msgs, [])

    def test_info_notices_are_batched_per_poll(self):
        f = Feed()
        f.step(procs=[], logins=[])
        f.step(procs=[proc(90, "train", rss=10 * GiB, start=started_ago(30, T0 + 15))],
               logins=[{"user": "bob", "tty": "pts/1", "since": "", "from": "198.51.100.7"}])
        self.assertEqual(len(f.rec.msgs), 1)
        self.assertIn("login", f.rec.text())
        self.assertIn("new workload", f.rec.text())
        self.assertEqual(f.rec.text().count("[h1]"), 1)


class MemoryAndOomTests(unittest.TestCase):
    def test_oom_kill_is_critical_and_names_the_victim(self):
        f = Feed()
        victim = proc(5, "hog", rss=30 * GiB, start=started_ago(600))
        f.step(procs=[victim], oom_kill=1)
        f.step(procs=[], oom_kill=2)
        self.assertEqual(f.rec.levels(), ["crit"])
        self.assertIn("OOM killer fired", f.rec.text())
        self.assertIn("hog", f.rec.text())

    def test_ram_low_fires_once_and_resolves(self):
        f = Feed()
        f.step(mem_avail=3 * GiB)
        f.step(mem_avail=3 * GiB)
        f.step(mem_avail=40 * GiB)
        self.assertEqual(f.rec.levels(), ["crit", "ok"])
        self.assertIn("RAM critically low", f.rec.msgs[0][1])

    def test_ram_jump(self):
        f = Feed(ram_jump_gib=16.0)
        f.step(mem_total=256 * GiB, mem_avail=200 * GiB)
        f.step(mem_total=256 * GiB, mem_avail=150 * GiB)
        self.assertIn("RAM use up", f.rec.text())

    def test_process_leak(self):
        f = Feed()
        f.step(procs=[proc(9, "leaky", rss=2 * GiB, start=started_ago(900))])
        f.step(procs=[proc(9, "leaky", rss=12 * GiB, start=started_ago(900))])
        self.assertIn("Leak?", f.rec.text())


class DiskTests(unittest.TestCase):
    def test_disk_warn_then_crit_then_resolved(self):
        f = Feed(disk_fill_gib=1000.0)
        f.step(disks=[disk(free_gib=80)])
        f.step(disks=[disk(free_gib=30)])   # escalation: one crit, no "resolved" for the warning
        f.step(disks=[disk(free_gib=60)])   # back down to warn: silent
        f.step(disks=[disk(free_gib=500)])
        self.assertEqual(f.rec.levels(), ["warn", "crit", "ok"])

    def test_disk_filling_fast(self):
        f = Feed(disk_fill_gib=20.0)
        f.step(disks=[disk(free_gib=500)])
        f.step(disks=[disk(free_gib=450)])
        self.assertIn("filling fast", f.rec.text())


class GpuTests(unittest.TestCase):
    def test_gpu_job_start_and_end(self):
        f = Feed(gpu_busy_alerts=False)
        p = proc(7, "train", start=started_ago(600))
        f.step(procs=[p], gpus=[gpu()])
        f.step(procs=[p], gpus=[gpu(mem_used=20 * GiB, procs=[(7, 19 * GiB)])])
        self.assertIn("new GPU job", f.rec.text())
        f.rec.clear()
        f.step(procs=[], gpus=[gpu()])
        self.assertIn("GPU job ended", f.rec.text())

    def test_vram_jump_and_hot_gpu(self):
        f = Feed(gpu_busy_alerts=False)
        f.step(gpus=[gpu(mem_used=1 * GiB)])
        f.step(gpus=[gpu(mem_used=30 * GiB, temp=95.0)])
        self.assertIn("VRAM up", f.rec.text())
        self.assertIn("crit", f.rec.levels())

    def test_nvidia_smi_failure_is_critical(self):
        f = Feed()
        f.step(gpus=[gpu()])
        f.step(gpus=[], gpu_error="Unable to determine the device handle for GPU0: Unknown Error")
        self.assertEqual(f.rec.levels(), ["crit"])
        self.assertIn("nvidia-smi failing", f.rec.text())

    def test_hosts_without_gpus_are_quiet(self):
        f = Feed()
        f.step(gpus=[])
        f.step(gpus=[])
        self.assertEqual(f.rec.msgs, [])


class HostStateTests(unittest.TestCase):
    def test_unreachable_and_recovery(self):
        f = Feed()
        f.step()
        for _ in range(3):
            f.mon.failed("ssh: connect timed out")
        self.assertEqual(f.rec.levels(), ["crit"])
        f.step()
        self.assertEqual(f.rec.levels(), ["crit", "ok"])

    def test_reboot_detected(self):
        f = Feed()
        f.step()
        f.step(boot_time=BOOT + 9_000)
        self.assertIn("host rebooted", f.rec.text())

    def test_mute_drops_warnings_but_not_critical(self):
        f = Feed()
        f.step()
        f.mon.muted_until = f.now + 3600
        f.step(disks=[disk(free_gib=80)])
        f.step(oom_kill=1)
        f.step()                             # disk recovers: no ✅ for an alert that was never delivered
        self.assertEqual(f.rec.levels(), ["crit"])

    def test_containers_grouped(self):
        f = Feed()
        def c(i):
            return proc(200 + i, "worker", cgroup="/system.slice/docker-%012x%s.scope" % (i + 1, "0" * 52))
        f.step(procs=[c(0)])
        f.step(procs=[c(0), c(1), c(2)])
        self.assertIn("2 container(s) started", f.rec.text())

    def test_active_summary(self):
        f = Feed()
        f.step(disks=[disk(free_gib=80)])
        self.assertIn("disk / 92.0% full", f.mon.active_summary())


if __name__ == "__main__":
    unittest.main()
