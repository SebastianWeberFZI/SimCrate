"""Further sim host processes of one service (X22, E54).

Worker 0 - the sim host the container starts - starts workers 1 .. N-1 as processes of
itself, with the same arguments and ``MLPS_WORKER_INDEX`` set; each of them finds its port
and slots from it (``server.worker_layout``). Worker 0's main loop calls ``check()`` every
second: a worker that has ended is started again after a pause, so the level keeps its
capacity (the hub sees it as unreachable meanwhile). Starting from the main thread matters:
the parent-death signal belongs to the thread that started a process, and the main thread
lives as long as worker 0.

Every worker runs in a process group of its own; when it ends, whatever it left (its Java
child, Renode, a harness) is killed with the group, so that a restarted worker does not meet
the old children on the same slot ports, and worker 0 reaps such processes if they were
handed to it (it is PID 1 in the container). The workers end with worker 0: on Linux they get
SIGTERM when it ends (``PR_SET_PDEATHSIG``, set by the worker itself in ``die_with_parent``),
even when it is killed, and ``stop()`` ends them on an orderly shutdown.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time

LOG = logging.getLogger("mlps_simhost.workers")

#: pause before a worker that ended is started again (and the minimum time between two starts)
RESTART_DELAY_S = 5.0


def die_with_parent() -> None:
    """Called by a worker at its start: SIGTERM when worker 0 ends (``PR_SET_PDEATHSIG``), and an exit
    right away if it has already ended (the parent named in MLPS_WORKER_PARENT is no longer the parent).
    The worker sets this itself, so worker 0 starts it without code between fork and exec (gRPC's
    threads are running by then)."""
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes

        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, int(signal.SIGTERM), 0, 0, 0)
    except (OSError, AttributeError):
        return
    parent = os.environ.get("MLPS_WORKER_PARENT", "")
    if parent.isdigit() and os.getppid() != int(parent):
        LOG.warning("Worker 0 (pid %s) has already ended - this worker ends too", parent)
        raise SystemExit(0)


def _kill_group(pgid: int, sig: int = signal.SIGKILL) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:   # the group is gone (or was never ours)
        pass


def _orphans(groups: set[int]) -> tuple[list[int], set[int]]:
    """Zombies handed to this process (ppid = us) from the groups of ended workers, and the groups
    that still have a process at all."""
    me, zombies, alive = os.getpid(), [], set()
    try:
        entries = [e for e in os.listdir("/proc") if e.isdigit()]
    except OSError:
        return [], set(groups)
    for entry in entries:
        try:
            with open(f"/proc/{entry}/stat") as fh:
                raw = fh.read()
        except OSError:
            continue
        rest = raw[raw.rfind(")") + 2:].split()
        try:
            state, ppid, pgrp = rest[0], int(rest[1]), int(rest[2])
        except (IndexError, ValueError):
            continue
        if pgrp in groups:
            alive.add(pgrp)
            if state == "Z" and ppid == me:
                zombies.append(int(entry))
    return zombies, alive


class Workers:
    def __init__(self, count: int, argv: list[str], restart_delay_s: float = RESTART_DELAY_S) -> None:
        self.count = count
        self.argv = list(argv)
        self.restart_delay_s = restart_delay_s
        self._procs: dict[int, subprocess.Popen] = {}
        self._started: dict[int, float] = {}
        self._ended: dict[int, float] = {}
        self._groups: set[int] = set()     # process groups of ended workers that may still hold processes
        self._stopping = False
        self.restarts = 0

    def _spawn(self, index: int) -> None:
        env = dict(os.environ)
        env["MLPS_WORKER_INDEX"] = str(index)
        env["MLPS_WORKER_PARENT"] = str(os.getpid())
        cmd = [sys.executable, "-m", "mlps_simhost", *self.argv]
        self._started[index] = time.monotonic()
        self._procs[index] = subprocess.Popen(cmd, env=env, start_new_session=True)
        LOG.info("Worker %d of %d started (pid %d)", index, self.count, self._procs[index].pid)

    def start(self) -> None:
        for index in range(1, self.count):
            self._spawn(index)

    def check(self) -> None:
        """From worker 0's main loop: clean up after ended workers and start them again."""
        if self._stopping:
            return
        now = time.monotonic()
        for index, proc in list(self._procs.items()):
            code = proc.poll()
            if code is None:
                continue
            if index not in self._ended:
                self._ended[index] = now
                LOG.warning("Worker %d ended (exit %s)", index, code)
                _kill_group(proc.pid)          # what the worker left: its children with their children
                self._groups.add(proc.pid)
            if now - max(self._ended[index], self._started.get(index, 0.0)) < self.restart_delay_s:
                continue
            try:
                self._spawn(index)
            except OSError as e:               # no processes or memory left: try again after the pause
                self._ended[index] = now
                LOG.error("Worker %d could not be started again: %s", index, e)
                continue
            self._ended.pop(index, None)
            self.restarts += 1
        if self._groups:
            zombies, alive = _orphans(self._groups)
            for pid in zombies:
                try:
                    os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    pass
            self._groups &= alive

    def pids(self) -> dict[int, int]:
        return {i: p.pid for i, p in self._procs.items() if p.poll() is None}

    def terminate(self) -> None:
        """Ask every worker to end (SIGTERM: it closes its sessions); ``wait`` collects them."""
        self._stopping = True
        for proc in self._procs.values():
            if proc.poll() is None:
                proc.terminate()

    def wait(self, timeout_s: float = 5.0) -> None:
        deadline = time.monotonic() + timeout_s
        for proc in self._procs.values():
            try:
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            _kill_group(proc.pid)

    def stop(self, timeout_s: float = 5.0) -> None:
        self.terminate()
        self.wait(timeout_s)
