# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
"""Keep a long-running service alive. Standard library only.

Checks every N seconds whether a service answers a liveness URL, and restarts
it if it does not. Deliberately simple: it starts processes, nothing else. It
never touches application state.

Three design decisions in here were expensive to learn. If you write your own
supervisor, take these:

1. THE LIVENESS PROBE MUST DO NOTHING.
   The first version polled a rich /api/health endpoint that read data files
   and provider statistics. Under load it took over three minutes to answer.
   The supervisor declared a perfectly healthy service dead and killed it in a
   loop. Use an endpoint that returns a constant.

2. WAIT UNTIL IT ANSWERS. NEVER GUESS A STARTUP TIME.
   The supervised service took under 60 seconds to boot in one measurement and
   twelve minutes in another. Any fixed sleep is eventually wrong, and when it
   is too short the freshly started process is declared dead on the next round
   and killed again.

3. KILL BY PID, NEVER BY IMAGE NAME.
   `taskkill /IM python.exe` (or `pkill -f python`) takes down the supervisor
   itself and every sibling process. Read the PID the service wrote and kill
   exactly that one — after confirming it is still the process you think it is,
   because operating systems reuse PIDs.

Plus a brake: at most MAX_RESTARTS_PER_HOUR per component. A broken build
should not restart forever.

Part of "The ORIX Code".
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

# ----------------------------------------------------------------------
#  Configure these
# ----------------------------------------------------------------------
HEALTH_URL = "http://127.0.0.1:5000/api/ping"   # must be cheap. see note 1.
LAUNCH_CMD = [sys.executable, "launcher.py"]    # how to (re)start the service
PID_FILE = Path("service_pid.txt")              # written by the service: "pid=1234"
LOG_FILE = Path("watchdog_log.txt")

CHECK_INTERVAL = 60          # seconds between rounds
HEALTH_TIMEOUT = 30          # per attempt
HEALTH_RETRIES = 3           # one timeout is not an outage
RETRY_PAUSE = 10             # between attempts
STARTUP_MAX_WAIT = 600       # see note 2 — wait, do not guess
STARTUP_POLL = 5
MAX_RESTARTS_PER_HOUR = 5

_restarts: list[float] = []


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def read_pid(pid_file: Path):
    """Read 'pid=<n>' from a PID file. Returns None if absent or unparsable."""
    try:
        for line in pid_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("pid="):
                return int(line.split("=", 1)[1].strip())
    except (OSError, ValueError):
        pass
    return None


def pid_alive(pid, expect="python") -> bool:
    """Is this PID running — and is it still the kind of process we expect?

    The `expect` check matters: operating systems reuse PIDs, so a bare
    "does this PID exist" would happily report a stranger's process as our
    healthy service.
    """
    if not pid:
        return False
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/fi", f"PID eq {pid}", "/fo", "csv", "/nh"],
                capture_output=True, text=True, timeout=15).stdout.lower()
            return expect.lower() in out
        out = subprocess.run(["ps", "-p", str(pid), "-o", "comm="],
                             capture_output=True, text=True, timeout=15).stdout.lower()
        return expect.lower() in out
    except Exception:
        return False


def health_ok() -> bool:
    """Ask the liveness endpoint, with retries. See note 1."""
    for attempt in range(HEALTH_RETRIES):
        try:
            with urllib.request.urlopen(HEALTH_URL, timeout=HEALTH_TIMEOUT) as r:
                if r.status == 200:
                    try:
                        if json.loads(r.read().decode("utf-8")).get("ok") is False:
                            return False
                    except (ValueError, UnicodeDecodeError):
                        pass          # non-JSON 200 still counts as alive
                    return True
        except Exception as e:
            if attempt == HEALTH_RETRIES - 1:
                log(f"   {HEALTH_URL} unreachable ({type(e).__name__}: {e})")
        if attempt < HEALTH_RETRIES - 1:
            time.sleep(RETRY_PAUSE)
    return False


def throttled() -> bool:
    now = time.time()
    _restarts[:] = [t for t in _restarts if now - t < 3600]
    return len(_restarts) >= MAX_RESTARTS_PER_HOUR


def kill_pid(pid) -> None:
    """Terminate exactly this PID. See note 3.

    Needed because a hung service keeps holding its port: a blind restart
    would then fail with "address already in use".
    """
    if not pid or not pid_alive(pid):
        return
    log(f"   terminating stale process PID {pid}")
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/f", "/pid", str(pid)],
                           capture_output=True, timeout=15)
        else:
            subprocess.run(["kill", "-9", str(pid)], capture_output=True, timeout=15)
        time.sleep(3)
    except Exception as e:
        log(f"   could not terminate PID {pid}: {e}")


def restart() -> bool:
    if throttled():
        log(f"STOP: {MAX_RESTARTS_PER_HOUR} restarts in the last hour. "
            f"Not trying again — this needs a human.")
        return False
    _restarts.append(time.time())
    attempt = f"attempt {len(_restarts)}/{MAX_RESTARTS_PER_HOUR} this hour"
    log(f"restarting service ({attempt}) ...")

    kill_pid(read_pid(PID_FILE))
    try:
        subprocess.run(LAUNCH_CMD, timeout=60, capture_output=True)
    except Exception as e:
        log(f"   launch failed: {e}")
        return False

    waited = 0                                  # see note 2
    while waited < STARTUP_MAX_WAIT:
        time.sleep(STARTUP_POLL)
        waited += STARTUP_POLL
        try:
            with urllib.request.urlopen(HEALTH_URL, timeout=10) as r:
                if r.status == 200:
                    log(f"   back after {waited}s ({attempt})")
                    return True
        except Exception:
            pass
        if waited % 60 == 0:
            log(f"   still waiting ({waited}s of max {STARTUP_MAX_WAIT}s)")

    log(f"   no answer after {STARTUP_MAX_WAIT}s ({attempt})")
    return False


def main() -> None:
    log("=" * 60)
    log(f"watchdog started — PID {os.getpid()}")
    log(f"   every {CHECK_INTERVAL}s | limit {MAX_RESTARTS_PER_HOUR} restarts/hour")
    log("=" * 60)
    while True:
        try:
            if health_ok():
                log(f"ok (PID {read_pid(PID_FILE)})")
            else:
                log("service not answering")
                restart()
        except Exception as e:
            # The watchdog must never die — nobody is watching the watchdog.
            log(f"round failed: {type(e).__name__}: {e}")
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
