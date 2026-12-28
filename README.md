# sysbot

[![CI](https://github.com/chence08/sysbot/actions/workflows/ci.yml/badge.svg)](https://github.com/chence08/sysbot/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**One Telegram bot that watches your Linux and GPU servers and tells you what an SRE would want to know.**

sysbot shows the `btop` and `nvtop` view of any number of hosts in a chat. It works out **where every
process came from**: a container, a systemd service, someone's SSH session in tmux, or a cron job. It
pushes alerts when something changes, for example a new training job grabbing 200 GB of VRAM, RAM
running out, a disk filling up, a GPU throttling, or the OOM killer firing.

- **Nothing to install on monitored hosts.** Each poll pipes a small, read-only collector script to
  `ssh host python3 -`. All you need is SSH access and Python 3.7+ on the host.
- **No dependencies.** It uses only the Python standard library.
- **Many hosts, one bot.** Add a `[[host]]` block per server. Every host has its own thresholds, alert
  state and mute.
- **Read-only.** The bot has no command that changes anything on a host.

```
⚠️ [gpu-1] RAM low: 6.3% available (46.7G)
48213     100% 402.7G VLLM::EngineCor  👤 alice · ssh 198.51.100.24 · tmux
...

ℹ️ [gpu-2] 🆕 new workload: 1 process
🐳 3f2a9c0d1e7b · bash /workspace/entrypoint.sh: 1 proc, 98% CPU, 18.2G RAM, 71.0G VRAM
2211873 root          98%  18.2G 🎮0:71.0G  42s
  python3 train.py --config configs/7b.yaml --run-name sweep-04
  lineage: containerd-shim-runc-v2 ▸ bash ▸ python3

🚨 [gpu-2] GPU1 (H100 80GB HBM3) at 93°C
✅ [gpu-2] resolved: GPU1 (H100 80GB HBM3) at 93°C
```

## Contents

- [Quick start](#quick-start)
- [Commands](#commands)
- [Killing processes](#killing-processes)
- [Alerts](#alerts)
- [Where did this process come from?](#where-did-this-process-come-from)
- [Running it for real](#running-it-for-real)
- [Moving the bot to another host](#moving-the-bot-to-another-host)
- [Configuration reference](#configuration-reference)
- [Security](#security)
- [How it works](#how-it-works)
- [Development](#development)

## Quick start

**1. Create a bot.** In Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot`, and
copy the token.

**2. Install sysbot** on the machine that will run the bot. This can be one of the monitored servers,
or any always-on box that can SSH to them.

```bash
pipx install git+https://github.com/chence08/sysbot
# or, without installing anything:
git clone https://github.com/chence08/sysbot && cd sysbot && export PYTHONPATH=$PWD/src
# (then use `python3 -m sysbot` wherever this README says `sysbot`)
```

**3. Configure** your token and hosts:

```bash
mkdir -p ~/.config/sysbot
cp config.example.toml ~/.config/sysbot/config.toml
$EDITOR ~/.config/sysbot/config.toml
```

```toml
[telegram]
token = "123456789:AA..."
chat_ids = []

[[host]]
name = "gpu-1"
ssh = "gpu-1"            # an alias from ~/.ssh/config, user@host, or "local"

[[host]]
name = "gpu-2"
ssh = "ops@gpu-2.example.com"
```

**4. Check it.** This validates the config, tests the token, and collects once from every host:

```
$ sysbot check
telegram: OK, bot @my_sysbot
chat_ids: none yet: send /start to the bot to learn yours

✓ gpu-1            gpu-1                  gpu-1, 64 CPU, 503G RAM, 8 GPU, 1873 procs, collected in 0.21s
✓ gpu-2            ops@gpu-2.example.com  gpu-2, 72 CPU, 744G RAM, 2 GPU, 1094 procs, collected in 0.16s
    note: containers shown by id (no docker socket access)
```

**5. Start it, then claim the bot.** Run `sysbot run` and send `/start` to your bot. It replies with your
chat id. Add the id to `chat_ids` and restart the bot. The bot ignores every chat not on that list.

```bash
sysbot run
```

**6. Keep it running** with `sysbot install-service`. See [Running it for real](#running-it-for-real).

Without Telegram, you can try everything from a terminal:

```bash
sysbot query /status          # any bot command, answered in the terminal
sysbot query /top gpu-1 5
sysbot dry-run                # live monitoring, alerts printed to stdout
```

## Commands

Commands cover every host unless you name one or more: `/top gpu-1`, `/gpu gpu-1 gpu-2`.

| Command | What you get |
|---|---|
| `/status [HOST]` | Every host: a compact overview. One host: CPU, a per-core load strip, load, RAM, swap, disks, GPUs, logins and active alerts. |
| `/cpu [HOST]` | The `btop` CPU panel: a bar per core, total load split into user/system/iowait/steal, a load history sparkline, clock range, CPU temperature and model. Machines with more than 96 cores get a one-block-per-core heatmap. |
| `/hosts` | Each host's target, reachability, uptime, CPU and GPU count, alerts, and mute state. |
| `/gpu [HOST]` | Per GPU: utilization, VRAM, temperature, power, throttle reasons, and each GPU process with its origin and lineage. Shows VRAM that no visible process accounts for. |
| `/top`, `/mem`, `/vram [HOST] [N]` | Top processes by CPU, RAM or VRAM, with their origin. |
| `/new [HOST] [MIN] [all]` | Processes started in the last MIN minutes (default 10), grouped by origin. Trivial ones are hidden unless you add `all`. |
| `/origins [HOST]` | CPU, RAM and VRAM summed per origin (container, service, session…). Shows who is using the machine. |
| `/proc PID [HOST]` | Command line, cwd, cgroup, start time, children and the full ancestor chain. |
| `/disk [HOST]` | Filesystems with space and inode usage. |
| `/alerts [HOST]` | Alert conditions that are active now. |
| `/mute [HOST] [MIN]`, `/unmute [HOST]` | Silence non-critical alerts. Default: 60 minutes, all hosts. Critical alerts still arrive. |
| `/config HOST` | The effective settings for a host. |
| `/kill [PID\|gpu] [HOST] [tree] [force]` | End a process, or every GPU process on a host, after a preview and a confirmation. Off by default. See [Killing processes](#killing-processes). |
| `/handover [HOST]` | Move the bot to another monitored host that has a standby copy. See [Moving the bot to another host](#moving-the-bot-to-another-host). |

## Killing processes

`/kill` is off until you set `allow_kill = true`, in `[defaults]` or for single hosts, and restart the bot.

1. `/kill` or `/kill HOST` lists the biggest GPU and CPU processes the bot may end, with commands to copy.
2. `/kill PID [HOST]` shows what the process is, what it uses, where it came from and what might restart it.
   Nothing is sent yet.
3. `/kill PID HOST confirm`, within 2 minutes, sends SIGTERM and reports whether the process ended.

Add `tree` to include all its descendants, such as GPU workers that would otherwise keep their VRAM. Add
`force` to send SIGKILL to a process that ignores SIGTERM.

`/kill gpu [HOST]` ends every GPU process on one host together with their descendants, to free all VRAM. It
previews and asks for confirmation in the same way. Afterwards it reads the GPUs again and reports the VRAM
actually freed, plus any process that is still there or was restarted.

The confirmation applies to the exact processes in the preview: the host checks each start time, so a PID
that has been reused is left alone. For a process of another account, the bot acts as that account through
`sudo -n`, which needs passwordless sudo on the host; the preview says so. It refuses init, kernel threads, itself, and processes the
host needs, such as `sshd`, `systemd`, `dockerd` and `tailscaled`. Each kill is logged.

## Alerts

There are four levels: ℹ️ info, ⚠️ warning, 🚨 critical, ✅ resolved.

- An ongoing condition alerts once, escalates from warning to critical, and sends ✅ when it clears.
  Dropping from critical back to warning is silent.
- Info notices from one poll arrive as one message.
- If the same command is launched again within 30 minutes, it isn't announced again. Batch jobs that
  respawn every minute stay quiet.

| Area | Alert |
|---|---|
| Workloads | 🆕 **new workload**: a new process that is heavy (≥50% CPU, ≥2 GiB RSS, or any VRAM), grouped by origin, with command, lineage and cwd · 📈 a long-running process becomes heavy |
| GPU | 🎮 new GPU job · GPU job ended (runtime, peak VRAM) · VRAM up ≥8 GiB in 5 min · VRAM ≥95% · temperature ≥85 / ≥92 °C · hardware, thermal or power-brake throttling · `nvidia-smi` failing · GPU count dropped (fell off the bus) · GPU busy / idle again |
| Memory | RAM available <10% / <5% (with the top consumers) · RAM up ≥32 GiB in 5 min (with the biggest growers) · a process growing ≥8 GiB in 5 min (leak?) · swap ≥25% · **OOM killer fired**, with the likely victim |
| CPU | CPU ≥95% for 4 polls · load ≥1.5 × cores |
| Disk | ≥90% / ≥95% full · losing ≥50 GiB in 10 min, with time until full · inodes ≥90% |
| Process table | zombies · processes stuck in D state · fork storm (+500 processes in one poll) |
| Host | 🔑 new login (user, tty, client IP) · containers started or stopped (grouped) · host rebooted · unreachable, then reachable again |
| The bot itself | 🛑 stopping (and whether the machine is shutting down) · 💥 crashing · ♻️ back, with how the previous run ended (clean stop, signal, watchdog, OOM, crash) and how long it was offline · 🔄 a host rebooted while the bot was offline |

Every threshold can be changed globally or per host. See [Configuration reference](#configuration-reference).

## Where did this process come from?

sysbot classifies each process by its cgroup and its parent chain:

| Origin | Example label |
|---|---|
| Docker container | `🐳 api (acme/api:1.2)`, or `🐳 3f2a9c0d1e7b · bash /entrypoint.sh` if the SSH user can't access the Docker socket |
| Podman container, Kubernetes pod | `🦭 podman 1a2b3c4d5e6f`, `☸ k8s pod 7c9e…` |
| systemd service | `⚙️ service nginx` |
| SSH / login session | `👤 alice · ssh 198.51.100.24 · tmux` |
| User unit / `systemd-run` | `👤 alice · user-jupyter` |
| cron | `⏰ cron` |

You also get the **lineage**, for example `sshd ▸ bash ▸ tmux: server ▸ bash ▸ python3`, and the
working directory (for processes the SSH user is allowed to inspect).

## Running it for real

```bash
sysbot install-service
```

This sets up a systemd **user** service, so no root is needed:

- **Starts at boot.** It enables lingering with `loginctl enable-linger`, so it runs without anyone
  logged in. If your system doesn't allow that, the installer prints the command to ask an admin for.
- **Restarts on any exit, forever.** Crashes, `kill -9` and the OOM killer are all covered.
- **Watchdog.** The bot pings systemd only while its loops make progress, so a hung bot is killed and
  restarted within about 1 minute.
- **Records why each run ended.** On the next start, the bot reports it in Telegram.

It also installs a **cron guardian**, which runs every minute and at boot. The guardian undoes
`systemctl --user stop` and `disable`, reinstalls a deleted or edited unit file, and starts the bot
directly if the user's systemd manager is unavailable. A lock file guarantees that only one instance
ever runs.

```bash
journalctl --user -u sysbot -f                                   # logs
touch ~/.local/state/sysbot/PAUSE && systemctl --user stop sysbot # stop on purpose; rm PAUSE to resume
sysbot install-service --no-guardian                             # systemd only
sysbot install-service --print                                   # show the unit and cron lines, change nothing
sysbot uninstall-service
```

> **What this can't cover:** if the machine running the bot loses power or network, nothing on it can
> tell you. Run the bot on a machine other than the ones it watches, or run a second instance elsewhere.

## Moving the bot to another host

The bot can move itself, from Telegram, to any monitored host that has a **standby copy**: sysbot
installed and configured with the same bot token, but no service running. This is handy before planned
maintenance on the machine that runs the bot.

Set up a standby on a host once:

```bash
git clone https://github.com/chence08/sysbot ~/.local/share/sysbot
mkdir -p ~/.config/sysbot && cp config.toml ~/.config/sysbot/ && chmod 600 ~/.config/sysbot/config.toml
```

Don't run `install-service` there. The config can list a different set of hosts; give each host the
`ssh` target that works *from that machine*. The bot finds the standby through `sysbot` on `PATH` or
`~/.local/share/sysbot`; set `sysbot_cmd` in the host's block if it lives elsewhere.

Then, in Telegram:

1. `/handover HOST` checks the standby over SSH: its version, that its token matches (only a hash is
   compared), that it can reach Telegram, that no copy already runs there, and which hosts it would watch.
   If all is well, it asks you to confirm.
2. `/handover HOST confirm` (within 2 minutes) moves the bot. The running copy stops reading Telegram,
   sends its state over (so reboot detection and restart notices carry on), and the standby installs and
   starts its service and guardian. Only when that copy is up does the old one remove its own service
   and guardian and exit. It is now the standby, and `/handover OLDHOST` moves the bot back.

If anything fails before the new copy is up, the bot keeps running where it was and tells you why.
`/handover` with no host shows where the bot runs now. Any number of hosts can hold a standby.

**One-way networks.** `/handover` pushes, so the machine running the bot must be able to SSH to the
target. Some networks only allow the other direction: for example, a machine shared into your Tailscale
network can be reached but can't connect back. To move the bot to a machine that the current host
can't reach, run this on the machine that should take over:

```bash
sysbot takeover            # finds the host running the bot among the hosts in this machine's config
sysbot takeover gpu-1      # or name it
```

It stops the running copy over SSH, takes its state and starts the service locally. If the local start
fails, it sends the bot back. A standby that can't reach the other hosts can only watch itself, and
`/handover` reports that before you confirm.

## Configuration reference

The config file is read from `-c PATH`, then `$SYSBOT_CONFIG`, then `./config.toml`, then
`~/.config/sysbot/config.toml`.

```toml
state_dir = "~/.local/state/sysbot"   # optional; lock, last-alive state, exit records, guardian log

[telegram]
token = "..."          # or $SYSBOT_TELEGRAM_TOKEN
chat_ids = [123]       # or $SYSBOT_CHAT_IDS="123,456". Alerts go to all of them.

[defaults]             # any key below, for all hosts
poll_secs = 15

[[host]]
name = "gpu-1"         # optional; 1–32 chars [A-Za-z0-9_.-]. Default: the ssh target
ssh = "gpu-1"          # required: ssh destination, or "local"
vram_warn_pct = 90     # any key below, for this host only
```

| Key | Default | Meaning |
|---|---|---|
| `poll_secs` | 15 | Seconds between collections |
| `ssh_timeout` | 40 | Seconds allowed for one collection |
| `ssh_args` | `[]` | Extra ssh arguments, e.g. `["-p", "2222", "-i", "~/.ssh/monitor"]` |
| `python` | `"python3"` | Interpreter on the host (3.7+) |
| `allow_kill` | `false` | Allow [`/kill`](#killing-processes) on the host |
| `sysbot_cmd` | `""` | How `/handover` runs sysbot on the host. Empty: `sysbot` on `PATH`, else `~/.local/share/sysbot` |
| `redact_cmdlines` | `true` | Mask secrets in command lines on the host, before they are sent anywhere |
| `unreachable_after` | 3 | Failed polls before a host is reported unreachable |
| `new_proc_min_age` | 20 | Ignore processes younger than this (seconds) |
| `heavy_cpu_pct` / `heavy_rss_gib` | 50 / 2 | A process counts as "heavy" at this CPU % or RSS, or with any VRAM |
| `new_proc_ignore` | shells, sshd, tmux, monitoring tools | Regex of process names never announced as new |
| `repeat_cooldown_secs` | 1800 | Re-announce the same command at most this often |
| `proc_rss_growth_gib` | 8 | Leak alert: one process growing this much within `growth_window_secs` |
| `growth_window_secs` | 300 | Window for RAM, VRAM and leak growth alerts |
| `ram_avail_warn_pct` / `ram_avail_crit_pct` | 10 / 5 | Available RAM thresholds |
| `ram_jump_gib` | 32 | Host RAM use rising this much within the window |
| `swap_warn_pct` | 25 | |
| `cpu_warn_pct` / `cpu_warn_polls` | 95 / 4 | CPU saturated for N polls |
| `load_warn_per_cpu` | 1.5 | 1-minute load per core |
| `vram_jump_gib` / `vram_warn_pct` | 8 / 95 | |
| `gpu_temp_warn` / `gpu_temp_crit` | 85 / 92 | °C |
| `gpu_busy_alerts` / `gpu_busy_pct` / `gpu_busy_polls` | true / 50 / 2 | GPU became busy / idle again |
| `disk_warn_pct` / `disk_crit_pct` | 90 / 95 | |
| `disk_fill_gib` / `disk_fill_window_secs` | 50 / 600 | Free space dropping this fast |
| `inode_warn_pct` | 90 | |
| `zombie_warn` / `dstate_warn` / `proc_spike` | 20 / 10 / 500 | |
| `info_alerts` | true | `false` = only warnings and critical alerts |
| `container_alerts` | true | Container start/stop notices. Turn off on hosts that churn containers. |
| `max_listed` | 8 | Processes listed in one new-workload alert |

Unknown keys and wrong types are errors, with a "did you mean" hint. The flat single-host config of
earlier versions (`telegram_token`, `chat_ids`, `ssh_host` at the top level) is still accepted.

## Security

- **Only listed chats.** The bot answers only the chats in `chat_ids`. Any other chat can only learn its
  own id, by sending `/start`.
- **Read-only, unless you allow `/kill`.** With `allow_kill = true`, everyone in a listed chat can end
  almost any process the bot's account may, including other users' where it has passwordless sudo, so think twice before enabling it for a group chat. No
  other command changes anything on a monitored host, except `/handover`, which moves the bot itself. The collector reads `/proc` and runs
  `nvidia-smi`, `who` and, if allowed, `docker ps`.
- **Secrets are masked before they leave the host.** In command lines, the values of flags and
  variables ending in `token`, `password`, `secret`, `api_key`, `access_key` and similar are replaced
  with `***`, as are credentials in URLs (`postgres://user:***@db`). It's pattern based, so treat it as
  a safety net. Telegram chats are not end-to-end encrypted.
- **Least privilege.** Use a dedicated SSH user for monitoring. Without root it still sees every
  process, but not other users' cwd. Container names need Docker socket access, which is root-equivalent.
  Without it, containers appear by id and entrypoint, which is usually enough.
- **Protect the token.** Keep `config.toml` readable only by you (`chmod 600`). It is in `.gitignore`.

## How it works

```
             ┌──────────── bot (one process) ────────────┐
Telegram ◄──►│ getUpdates loop ── commands ──┐           │
             │ sender queue ◄── alerts ──┐   │           │
             │                           │   ▼           │
             │  per host: thread → Collector → Snapshot → Monitor
             └──────────────│────────────────────────────┘
                            │  ssh -C host python3 - < collector.py   (multiplexed, ControlPersist)
                            ▼
                   /proc, nvidia-smi, who, docker ps  →  one JSON snapshot
```

- `collector.py` is self-contained and compatible with Python 3.7. It prints one JSON snapshot of
  `/proc` (every process's cgroup, parent, CPU ticks, RSS and command line), memory, disks, GPUs and
  logins. All history and deltas live in the bot.
- `Snapshot` computes CPU % from successive snapshots, attributes VRAM to processes, and classifies
  each process's origin.
- `Monitor` holds alert state per host: tiered conditions, events with cooldowns, and batched info notices.
- The Telegram client keeps connections alive, connects with a short timeout, retries, and sends from a
  queue. It was built on a network that silently dropped about 1 in 8 new TLS connections.

Requirements: **bot machine:** Python 3.11+, `ssh`, and network access to `api.telegram.org`.
**Monitored hosts:** Linux, Python 3.7+, and `nvidia-smi` for GPU data (optional).

## Development

```bash
git clone https://github.com/chence08/sysbot && cd sysbot
python3 -m unittest discover -s tests -t tests     # no dependencies needed
ruff check .
PYTHONPATH=src python3 -m sysbot -c config.toml query /status
```

Issues and pull requests are welcome. Please keep the collector stdlib-only and Python 3.7 compatible,
and add a test for any new alert.

## License

[MIT](LICENSE)
