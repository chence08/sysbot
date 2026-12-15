import unittest

from helpers import BOOT, CLK, GiB, gpu, proc, raw

from sysbot.snapshot import Snapshot

CID = "0123456789ab" + "c" * 52


def snap(procs, **kw):
    return Snapshot(raw(procs=procs, **kw), label="h1")


class OriginTests(unittest.TestCase):
    def test_docker_without_socket_uses_id_and_entrypoint(self):
        s = snap([proc(10, "containerd-shim", user="root", cgroup="/system.slice/containerd.service"),
                  proc(11, "bash", ppid=10, cmd="bash /entry.sh", cgroup="/system.slice/docker-%s.scope" % CID),
                  proc(12, "python3", ppid=11, cmd="python3 serve.py", cgroup="/system.slice/docker-%s.scope" % CID)])
        self.assertEqual(s.origin(12), ("docker:0123456789ab", "🐳 0123456789ab · bash /entry.sh"))

    def test_docker_with_socket_uses_name(self):
        s = snap([proc(12, "python3", cgroup="/system.slice/docker-%s.scope" % CID)],
                 docker={CID: {"name": "api", "image": "acme/api:1.2"}})
        self.assertEqual(s.origin(12)[1], "🐳 api (acme/api:1.2)")

    def test_systemd_service(self):
        s = snap([proc(20, "nginx", cgroup="/system.slice/nginx.service")])
        self.assertEqual(s.origin(20), ("svc:nginx", "⚙️ service nginx"))

    def test_ssh_session_with_ip_and_tmux(self):
        sess = "/user.slice/user-1000.slice/session-7.scope"
        s = snap([proc(30, "sshd", user="root", cmd="sshd: alice@pts/2", cgroup=sess),
                  proc(31, "tmux: server", ppid=30, cgroup=sess),
                  proc(32, "python3", ppid=31, cgroup=sess)],
                 logins=[{"user": "alice", "tty": "pts/2", "since": "", "from": "198.51.100.9"}])
        self.assertEqual(s.origin(32)[1], "👤 alice · ssh 198.51.100.9 · tmux")

    def test_user_unit(self):
        s = snap([proc(40, "python3", cgroup="/user.slice/user-1000.slice/user@1000.service/app.slice/"
                                            "run-p123-i456.scope")])
        self.assertTrue(s.origin(40)[1].startswith("👤 alice · user-"))

    def test_kernel_thread_and_missing_pid(self):
        s = snap([proc(2, "kthreadd", ppid=0, user="root", cgroup="/"), proc(3, "kworker", ppid=2, cgroup="/")])
        self.assertEqual(s.origin(3)[0], "kernel")
        self.assertEqual(s.origin(999)[0], "gone")

    def test_lineage_collapses_repeats(self):
        s = snap([proc(50, "sshd"), proc(51, "bash", ppid=50), proc(52, "bash", ppid=51), proc(53, "python3", ppid=52)])
        self.assertEqual(s.chain_str(53), "sshd ▸ bash×2 ▸ python3")


class DeltaTests(unittest.TestCase):
    def test_cpu_percent_from_two_snapshots(self):
        p0 = proc(60, "spin", cpu_ticks=0, start=0)
        p1 = proc(60, "spin", cpu_ticks=15 * CLK, start=0)   # 15 CPU-seconds in 15 s = 100%
        a = Snapshot(raw(ts=BOOT + 1000, procs=[p0], cpu_total=0, cpu_idle=0), label="h")
        b = Snapshot(raw(ts=BOOT + 1015, procs=[p1], cpu_total=1000, cpu_idle=750), a, label="h")
        self.assertAlmostEqual(b.procs[60]["cpu"], 100.0)
        self.assertAlmostEqual(b.cpu_pct, 25.0)

    def test_gpu_memory_is_attributed_to_processes(self):
        s = snap([proc(70, "train")], gpus=[gpu(procs=[(70, 10 * GiB)])])
        self.assertEqual(s.procs[70]["vram"], 10 * GiB)
        self.assertEqual(s.procs[70]["gpus"], [0])


if __name__ == "__main__":
    unittest.main()
