"""Resource use of processes and of the host, read from /proc and the cgroup (X22).

The sim host reports for every session the CPU seconds and the resident memory of its child
process and all its descendants (a Java child with Renode/Mono, a DRAMSys harness, gem5); the hub
learns from it how much one session of a level needs and how much the host still has. Only
Linux; elsewhere the functions return empty values instead of failing.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

PROC = Path("/proc")
try:
    CLK_TCK = os.sysconf("SC_CLK_TCK")
    PAGE = os.sysconf("SC_PAGE_SIZE")
except (AttributeError, ValueError, OSError):   # not Linux
    CLK_TCK, PAGE = 100, 4096


def _stat(pid: int, with_children: bool = True) -> tuple[int, float, int, int] | None:
    """(ppid, cpu seconds, rss bytes, start time in clock ticks) of a process, None if it is gone.

    The CPU seconds include those of its children that have ended and were waited for (cutime,
    cstime): when Renode is restarted below the Java child (D59) or a harness ends, the sum over a
    process tree does not drop. ``with_children=False``: the process's own threads only."""
    try:
        raw = (PROC / str(pid) / "stat").read_text()
    except OSError:
        return None
    rest = raw[raw.rfind(")") + 2:].split()   # the command name may contain spaces and parentheses
    try:
        ticks = int(rest[11]) + int(rest[12])
        if with_children:
            ticks += int(rest[13]) + int(rest[14])
        return int(rest[1]), ticks / CLK_TCK, int(rest[21]) * PAGE, int(rest[19])
    except (IndexError, ValueError):
        return None


def _parents() -> dict[int, int]:
    out: dict[int, int] = {}
    try:
        entries = [e for e in os.listdir(PROC) if e.isdigit()]
    except OSError:
        return out
    for e in entries:
        st = _stat(int(e))
        if st is not None:
            out[int(e)] = st[0]
    return out


def tree(pids: list[int], parents: dict[int, int] | None = None) -> list[int]:
    """The processes and all their descendants that are still alive."""
    parents = _parents() if parents is None else parents
    children: dict[int, list[int]] = {}
    for pid, ppid in parents.items():
        children.setdefault(ppid, []).append(pid)
    out, todo = [], [p for p in pids if p in parents]
    while todo:
        p = todo.pop()
        out.append(p)
        todo.extend(children.get(p, []))
    return sorted(set(out))


def usage(pids: list[int], parents: dict[int, int] | None = None) -> dict:
    """CPU seconds and resident memory of the processes with their descendants; ``root`` names the
    first process (pid and start time), so that a reader can tell a new session in the same slot."""
    procs = tree(pids, parents)
    cpu, rss = 0.0, 0
    root = None
    for p in procs:
        st = _stat(p)
        if st is not None:
            cpu += st[1]
            rss += st[2]
            if pids and p == pids[0]:
                root = f"{p}:{st[3]}"
    out: dict = {"processes": len(procs), "cpuS": round(cpu, 3), "rssMB": round(rss / 2**20, 1)}
    if root is not None:
        out["root"] = root
    return out


def own_usage() -> dict:
    """The calling process alone, its own threads only (an in-process driver such as fmi3 or reference,
    or the relaying of a sim host for its child processes); the CPU of ended children (cutime, the
    Java children of closed sessions) is not counted - it is not the sim host's work."""
    st = _stat(os.getpid(), with_children=False)
    return {"cpuS": round(st[1], 3), "rssMB": round(st[2] / 2**20, 1)} if st else {}


def _meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        for line in (PROC / "meminfo").read_text().splitlines():
            key, _, value = line.partition(":")
            parts = value.split()
            if parts and parts[0].isdigit():
                out[key] = int(parts[0]) * 1024
    except OSError:
        pass
    return out


def _cgroup_file(name: str) -> str | None:
    try:
        return (Path("/sys/fs/cgroup") / name).read_text().strip()
    except OSError:
        return None


def cpu_times() -> dict | None:
    """E54: CPU seconds of the whole host since its boot (first line of /proc/stat, not limited to the
    container): busy (user, nice, system, irq, softirq, steal), total, and steal alone - the time the
    hypervisor gave the virtual CPUs to someone else. None where /proc/stat cannot be read."""
    try:
        with open(PROC / "stat") as fh:
            first = fh.readline().split()
    except OSError:
        return None
    if not first or first[0] != "cpu":
        return None
    try:
        v = [int(x) for x in first[1:9]] + [0] * max(0, 8 - len(first[1:9]))
    except ValueError:
        return None
    user, nice, system, idle, iowait, irq, softirq, steal = v[:8]
    total = user + nice + system + idle + iowait + irq + softirq + steal
    return {"busyS": round((total - idle - iowait) / CLK_TCK, 2), "totalS": round(total / CLK_TCK, 2),
            "stealS": round(steal / CLK_TCK, 2)}


def host() -> dict:
    """Cores and memory of the host as this container sees them, plus the cgroup's limit and use."""
    try:
        cores = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cores = os.cpu_count() or 1
    mem = _meminfo()
    out: dict = {"t": round(time.time(), 3), "cores": cores,
                 "memTotalMB": round(mem.get("MemTotal", 0) / 2**20, 1),
                 "memAvailableMB": round(mem.get("MemAvailable", 0) / 2**20, 1)}
    try:
        out["load1"] = round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        pass
    cpu = cpu_times()
    if cpu is not None:
        out["cpu"] = cpu
    current, limit = _cgroup_file("memory.current"), _cgroup_file("memory.max")
    if current and current.isdigit():
        out["cgroupMemMB"] = round(int(current) / 2**20, 1)
    if limit and limit.isdigit():
        out["cgroupMemMaxMB"] = round(int(limit) / 2**20, 1)
    cpu_max = _cgroup_file("cpu.max")
    if cpu_max and not cpu_max.startswith("max"):
        quota, _, period = cpu_max.partition(" ")
        if quota.isdigit() and period.isdigit() and int(period) > 0:
            out["cgroupCores"] = round(int(quota) / int(period), 2)
    return out
