# Changelog

## 1.6.0 (2026-12-28)

- `/kill gpu [HOST]` ends every GPU process on a host, with their descendants, to free all VRAM. After the
  usual preview and confirmation it reports VRAM before and after, and names anything left or restarted.

## 1.5.0 (2026-12-28)

- `/kill` can end other accounts' processes: it acts as the process's owner through `sudo -n`, so the bot's
  account needs passwordless sudo on that host. The preview says when sudo will be used.

## 1.4.0 (2026-12-28)

- New `/kill` command: list the biggest GPU and CPU processes, preview one, and end it after a
  confirmation. SIGTERM by default, `force` for SIGKILL, `tree` to include descendants. It checks process
  start times so a reused PID is never hit, and refuses processes the host needs.
- `/kill` is off by default. Set the new option `allow_kill = true` for the hosts where you want it.

## 1.3.0 (2026-12-16)

- New `sysbot takeover [HOST]`: run on a standby to pull the bot to it over SSH. Use it where the network
  only allows connections towards the bot's host, so `/handover` can't push. It stops the running copy
  quietly, takes its state, starts the service locally, and sends the bot back if that fails.
- New subcommand `handover-release`, which `takeover` runs over SSH.
- When `/handover` can't reach a host over SSH, it suggests running `sysbot takeover` on that host.

## 1.2.0 (2026-12-16)

- New `/handover HOST` command: move the running bot to another monitored host that has a standby copy,
  from Telegram. It checks the standby first (version, matching token, Telegram reachable, no copy
  running), asks for confirmation, carries the bot's state over, and retires the old copy only once the
  new one is up. On any failure the bot stays where it was. `/handover` alone shows where the bot runs.
- New host option `sysbot_cmd` for standbys that aren't on `PATH` or in `~/.local/share/sysbot`.
- New subcommands `handover-check` and `handover-receive`, which `/handover` runs over SSH.
- `/hosts` says which machine runs the bot.
- `uninstall-service` gains an internal no-stop mode, and the test suite can no longer touch the real
  systemd or crontab of the machine running it.

## 1.1.1 (2026-12-16)

- Alerts are no longer dropped when Telegram is unreachable. The sender used to give up after about
  50 seconds; it now keeps retrying (backing off to once a minute) for up to 24 hours, and a message
  delivered more than 2 minutes late says when it was raised. This matters after a power cut, when the
  internet often comes back minutes after the hosts.
- Every alert sent is now written to the log (`journalctl --user -u sysbot`), so alerts can be audited.

## 1.1.0 (2026-12-16)

- New `/cpu` command: a `btop`-style per-core view with a bar for each core, the user/system/iowait/steal
  split, a sparkline of recent total load, the clock range, CPU temperature and the CPU model. Hosts with
  more than 96 cores get a compact heatmap instead.
- The single-host `/status` now includes a one-character-per-core load strip.
- The collector (protocol version 3) also reports per-core counters, per-core clocks from cpufreq, the
  CPU temperature (coretemp, k10temp, zenpower, SoC sensors, or ACPI thermal zones as a fallback) and the
  CPU model, including common Arm Neoverse cores.

## 1.0.1 (2026-12-16)

- Fix a race where two threads writing `state.json` at the same moment could collide on one temp file
  and skip a write ("could not write state.json" warning).

## 1.0.0 (2026-12-16)

First public release.

- Monitor any number of Linux hosts from one Telegram bot, over SSH or locally. Nothing is installed on
  the monitored hosts.
- Queries: `/status`, `/hosts`, `/gpu`, `/top`, `/mem`, `/vram`, `/new`, `/origins`, `/proc`, `/disk`, `/alerts`.
- Process origin detection: Docker/Podman containers, Kubernetes pods, systemd services, SSH sessions (with
  client IP, tmux/screen), user units, cron. Full process lineage.
- Alerts for new workloads, GPU jobs, RAM/VRAM jumps, leaks, OOM kills, disk fill rate, GPU temperature and
  throttling, nvidia-smi failures, zombies, D-state, fork storms, logins, containers, reboots and
  unreachable hosts. Tiered warn/crit alerts with resolution notices, per-poll batching, repeat suppression
  and per-host muting.
- Secrets in command lines (tokens, passwords, API keys, URL credentials) are masked before they leave the host.
- Resilient by design: keep-alive Telegram client with retries, systemd user service with watchdog, cron
  guardian, single-instance lock, shutdown and comeback notices that explain how the previous run ended.
- `sysbot check`, `sysbot query`, `sysbot dry-run`, `sysbot install-service`.
