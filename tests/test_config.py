import unittest

import helpers  # noqa: F401  (sets sys.path)

from sysbot.config import DEFAULTS, ConfigError, parse

BASE = {"telegram": {"token": "123:abc", "chat_ids": [42]},
        "host": [{"name": "gpu-1", "ssh": "gpu-1"}, {"ssh": "alice@203.0.113.5", "poll_secs": 30}]}


class ConfigTests(unittest.TestCase):
    def test_multi_host_with_defaults_and_overrides(self):
        cfg = parse(dict(BASE, defaults={"poll_secs": 20, "disk_warn_pct": 80}), env={})
        self.assertEqual([h.name for h in cfg.hosts], ["gpu-1", "203.0.113.5"])
        self.assertEqual(cfg.hosts[0]["poll_secs"], 20)
        self.assertEqual(cfg.hosts[1]["poll_secs"], 30)
        self.assertEqual(cfg.hosts[1]["disk_warn_pct"], 80)
        self.assertEqual(cfg.hosts[0]["ram_avail_crit_pct"], DEFAULTS["ram_avail_crit_pct"])
        self.assertEqual(cfg.chat_ids, [42])
        self.assertEqual(cfg.token, "123:abc")

    def test_local_host_defaults_to_hostname(self):
        cfg = parse({"host": [{"ssh": "local"}]}, env={})
        self.assertTrue(cfg.hosts[0].local)
        self.assertTrue(cfg.hosts[0].name)

    def test_legacy_flat_format(self):
        cfg = parse({"telegram_token": "t", "chat_ids": [1], "ssh_host": "box", "poll_secs": 5}, env={})
        self.assertEqual(cfg.hosts[0].target, "box")
        self.assertEqual(cfg.hosts[0]["poll_secs"], 5)
        self.assertEqual(cfg.token, "t")

    def test_environment_overrides(self):
        cfg = parse(BASE, env={"SYSBOT_TELEGRAM_TOKEN": "env-token", "SYSBOT_CHAT_IDS": "7, 8"})
        self.assertEqual(cfg.token, "env-token")
        self.assertEqual(cfg.chat_ids, [7, 8])

    def test_errors(self):
        cases = [
            ({"host": []}, "no hosts"),
            ({"host": [{"name": "a"}]}, "'ssh' is required"),
            ({"host": [{"ssh": "a"}, {"ssh": "A"}]}, "duplicate"),
            ({"host": [{"ssh": "a", "name": "bad name"}]}, "name"),
            ({"host": [{"ssh": "a", "pol_secs": 3}]}, "did you mean 'poll_secs'"),
            ({"host": [{"ssh": "a", "poll_secs": "fast"}]}, "poll_secs must be int"),
            ({"host": [{"ssh": "a"}], "defaults": {"info_alerts": "yes"}}, "info_alerts must be bool"),
            ({"host": [{"ssh": "a", "new_proc_ignore": "("}]}, "regex"),
            ({"host": [{"ssh": "a"}], "bogus": 1}, "unknown top-level"),
        ]
        for data, msg in cases:
            with self.subTest(msg=msg):
                with self.assertRaises(ConfigError) as cm:
                    parse(data, env={})
                self.assertIn(msg, str(cm.exception))


if __name__ == "__main__":
    unittest.main()
