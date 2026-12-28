"""Runs on the target host for /kill: `python3 - '<json>'`, like collector.py (stdlib only, Python 3.7+).

Request: {"targets": [[pid, start_ticks], ...], "signal": "TERM"|"KILL", "wait": seconds}
Prints {"results": {pid: outcome}} where outcome is one of
  exited    it is gone after the signal
  alive     the signal was sent but it is still running after `wait`
  gone      it had already exited
  changed   the pid now belongs to a different process; nothing was sent
  denied    not permitted (another user's process)
  refused   never a valid target (pid <= 1)
"""
import json
import os
import signal
import sys
import time


def stat_of(pid):
    """(state, start_ticks) or None if there is no such process."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            fields = f.read().decode("utf-8", "replace").rsplit(")", 1)[1].split()
        return fields[0], int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def running(pid, start):
    s = stat_of(pid)
    return s is not None and s[1] == start and s[0] not in ("Z", "X")


def send(pid, start, sig):
    """Signal the process only if it is still the one started at `start`. Returns an outcome, or None if sent."""
    if pid <= 1:   # 0 and negative numbers would address whole process groups
        return "refused"
    fd = None
    try:
        if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            try:
                fd = os.pidfd_open(pid)   # pins this process, so the pid can't be reused after the check
            except ProcessLookupError:
                return "gone"
            except OSError:
                fd = None                 # old kernel or sandbox: fall back to kill()
        s = stat_of(pid)
        if s is None or s[0] in ("Z", "X"):
            return "gone"
        if s[1] != start:
            return "changed"
        if fd is not None:
            signal.pidfd_send_signal(fd, sig)
        else:
            os.kill(pid, sig)
        return None
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "denied"
    finally:
        if fd is not None:
            os.close(fd)


def execute(req):
    sig = {"TERM": signal.SIGTERM, "KILL": signal.SIGKILL}[req["signal"]]
    results, waiting = {}, {}
    for pid, start in req["targets"]:
        outcome = send(int(pid), int(start), sig)
        if outcome is None:
            waiting[int(pid)] = int(start)
        else:
            results[int(pid)] = outcome
    deadline = time.time() + req.get("wait", 10)
    while waiting:
        for pid in [p for p, start in waiting.items() if not running(p, start)]:
            results[pid] = "exited"
            del waiting[pid]
        if time.time() >= deadline:
            break
        time.sleep(0.2)
    for pid in waiting:
        results[pid] = "alive"
    return {"results": results}


if __name__ == "__main__":
    print(json.dumps(execute(json.loads(sys.argv[1]))))
