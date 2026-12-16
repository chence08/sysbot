"""Command line: `sysbot [-c CONFIG] COMMAND`."""
import argparse
import concurrent.futures
import dataclasses
import json
import logging
import os
import sys

from . import __version__, handover, service
from . import config as cfgmod
from .fmt import gib
from .host import Collector
from .lifecycle import State
from .telegram import TgConn

EPILOG = """commands:
  run                 run the bot (default)
  check               validate the config, test the Telegram token and reach every host
  query CMD [ARGS]    answer one bot command in the terminal, e.g.  sysbot query /status
  dry-run             monitor without Telegram; alerts print to stdout
  install-service     install a systemd user service (+ cron guardian) that keeps the bot running
  uninstall-service   remove the service and the guardian
  takeover [HOST]     move the bot to this machine from the host running it (pulls over SSH; use when
                      that host cannot SSH here, so /handover from Telegram can't push)
  handover-check      (used by /handover over SSH) report whether this host can take over the bot
  handover-receive    (used by /handover over SSH) take over: adopt the state on stdin, start the service
  handover-release    (used by takeover over SSH) stop the bot here and print its state
  version             print the version

config: -c PATH, else $SYSBOT_CONFIG, ./config.toml, ~/.config/sysbot/config.toml
"""


def _setup_logging(verbose):
    fmt = "%(levelname)s %(name)s: %(message)s" if os.environ.get("JOURNAL_STREAM") else \
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format=fmt, datefmt="%H:%M:%S",
                        stream=sys.stderr)


def _load(args, need_hosts=True):
    path = cfgmod.find_config(args.config)
    try:
        return cfgmod.load(path)
    except cfgmod.ConfigError as e:
        sys.exit("sysbot: config error: %s" % e)


def _only(cfg, names):
    if not names:
        return cfg
    hosts = []
    for n in names:
        h = cfg.host(n)
        if h is None:
            sys.exit("sysbot: unknown host %r (configured: %s)" % (n, ", ".join(x.name for x in cfg.hosts)))
        hosts.append(h)
    return dataclasses.replace(cfg, hosts=hosts)


def cmd_check(cfg):
    ok = True
    print("config: %s" % cfg.path)
    print("state:  %s" % cfg.state_dir)
    if cfg.token:
        try:
            me = TgConn(cfg.token).call("getMe", {}, attempts=3)
            print("telegram: OK, bot @%s" % me["username"])
        except Exception as e:
            ok = False
            print("telegram: FAILED (%s)" % e)
    else:
        print("telegram: no token configured (dry-run and query still work)")
    print("chat_ids: %s" % (", ".join(map(str, cfg.chat_ids)) or "none yet: send /start to the bot to learn yours"))
    print()

    def probe(h):
        try:
            return h, Collector(h).collect(), None
        except Exception as e:
            return h, None, e

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(cfg.hosts))) as ex:
        for h, raw, err in ex.map(probe, cfg.hosts):
            if err:
                ok = False
                print("✗ %-16s %-22s %s" % (h.name, h.target, err))
                continue
            gpus = raw.get("gpus") or []
            notes = []
            if raw.get("gpu_error"):
                notes.append("nvidia-smi error: " + raw["gpu_error"][:80])
            if any("docker-" in p["cgroup"] for p in raw["procs"]) and not raw.get("docker"):
                notes.append("containers shown by id (no docker socket access)")
            print("✓ %-16s %-22s %s, %d CPU, %s RAM, %d GPU, %d procs, collected in %.2fs%s" % (
                h.name, h.target, raw["host"], raw["ncpu"], gib(raw["mem"]["MemTotal"], 0), len(gpus),
                len(raw["procs"]), raw["collect_secs"], "".join("\n    note: " + n for n in notes)))
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sysbot", description="Telegram monitoring for Linux and NVIDIA GPU hosts.",
                                 epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", help="config file (TOML)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="command", metavar="COMMAND")
    sub.add_parser("run")
    sub.add_parser("check")
    q = sub.add_parser("query")
    q.add_argument("--host", action="append", help="limit collection to these hosts")
    q.add_argument("text", nargs="+", help="bot command, e.g. /status or /top gpu-1 5")
    d = sub.add_parser("dry-run")
    d.add_argument("--host", action="append", help="only these hosts")
    i = sub.add_parser("install-service")
    i.add_argument("--no-guardian", action="store_true", help="don't install the cron guardian")
    i.add_argument("--no-start", action="store_true", help="install and enable, but don't start now")
    i.add_argument("--print", action="store_true", help="print the unit file and cron lines; change nothing")
    sub.add_parser("uninstall-service")
    sub.add_parser("guardian")
    sub.add_parser("handover-check")
    sub.add_parser("handover-receive")
    r = sub.add_parser("handover-release")
    r.add_argument("token_sha")
    r.add_argument("to")
    t = sub.add_parser("takeover")
    t.add_argument("host", nargs="?", help="the host running the bot (default: find it)")
    sub.add_parser("record-exit")
    sub.add_parser("version")
    args = ap.parse_args(argv)
    cmd = args.command or "run"
    _setup_logging(args.verbose)

    if cmd == "version":
        print("sysbot", __version__)
        return 0
    if cmd == "uninstall-service":
        return service.uninstall()

    if cmd == "handover-check":
        try:
            cfg = cfgmod.load(cfgmod.find_config(args.config))
        except cfgmod.ConfigError as e:
            print(json.dumps({"error": "config error: %s" % e}))
            return 0
        print(json.dumps(handover.check_info(cfg)))
        return 0

    cfg = _load(args)
    if cmd == "handover-receive":
        print(json.dumps(handover.receive(cfg, State(cfg.state_dir), sys.stdin.read())))
        return 0
    if cmd == "handover-release":
        print(json.dumps(handover.release(cfg, State(cfg.state_dir), args.token_sha, args.to)))
        return 0
    if cmd == "takeover":
        return handover.takeover(cfg, State(cfg.state_dir), args.host)
    if cmd == "record-exit":
        State(cfg.state_dir).record_exit()
        return 0
    if cmd == "guardian":
        print(service.guardian(cfg.path, State(cfg.state_dir)))
        return 0
    if cmd == "install-service":
        if args.print:
            print(service.unit_text(cfg.path))
            print("\n".join(service.cron_lines(cfg.path)))
            return 0
        if not cfg.token:
            print("warning: no Telegram token in %s; the service will exit until you add one" % cfg.path)
        return service.install(cfg.path, guardian=not args.no_guardian, start=not args.no_start)
    if cmd == "check":
        return cmd_check(cfg)

    from .bot import Bot  # imported late so `sysbot version` etc. stay fast
    if cmd == "query":
        logging.getLogger().setLevel(logging.ERROR)
        print(Bot(_only(cfg, args.host), dry_run=True).query(" ".join(args.text)))
        return 0
    if cmd == "dry-run":
        try:
            Bot(_only(cfg, args.host), dry_run=True).run_dry()
        except KeyboardInterrupt:
            return 0
    Bot(cfg).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
