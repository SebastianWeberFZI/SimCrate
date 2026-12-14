#!/usr/bin/env python3
"""Example client: one simulator service of the stack, used through the FMI 3.0 interface over gRPC.

The client leases a slot from the hub (or uses a given endpoint), instantiates the service, and
replays the call sequence of a queueing resource (``mlps_simhost.profile``, profile v2): a seeded
workload submits jobs and advances the simulator with ``DoStep``; at every early return the client
reads the completed job. Halfway through, it saves the FMU state (``getSerializedFMUState``, neutral
text format MLPSRS1), leases a SECOND slot, restores the state there, and continues on the new
instance -- the building block of moving a simulation between instances. At the end it drains the
queue and prints

  * the SHA-256 of all completions (job, time, queue length), as a fingerprint of the result,
  * the number of remote calls, the time the client waited for them, and the time the service
    spent in the simulator (``Result.service_seconds``), hence the overhead per round trip,
  * the start-up (lease and instantiation of the first instance) and the wall time per simulated
    second after it.

``--until`` replays the workload up to a simulated time instead of a number of jobs (used by
``client_bench.py``, the bench of the services on the server).

Checks (``--check``):

  reference  the same sequence with the local pure-Python reference driver; for the queueing-model
             service (level ``coarse``) both fingerprints must be equal byte for byte
  repeat     the same sequence a second time over the service; both fingerprints must be equal
  none       no check

Usage (from the repository root, stack running)::

    python3 simhost/examples/fmi_client.py --hub http://127.0.0.1:8090 --level coarse --check reference
    python3 simhost/examples/fmi_client.py --endpoint 127.0.0.1:50051 --jobs 500 --json result.json

Exit code 0 when the check passes (or none was asked for), 1 when fingerprints differ, 2 on errors.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

try:
    import mlps_simhost  # noqa: F401
except ImportError:   # run from the source tree without installation
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mlps_simhost.drivers.base import Driver, DriverError  # noqa: E402
from mlps_simhost.drivers.composite import HubLease  # noqa: E402
from mlps_simhost.drivers.reference import ReferenceQueueingDriver  # noqa: E402
from mlps_simhost.drivers.remote import RemoteFmi3Driver  # noqa: E402
from mlps_simhost.profile import ProfileSession  # noqa: E402


# -- workload ------------------------------------------------------------------------------------

def workload(seed: int, jobs: int, arrival_rate: float = 0.4,
             until: float | None = None) -> list[tuple[float, list[tuple[int, float]]]]:
    """Seeded events (time, [(job id, raw demand)]); about 40 % are wake-ups without a submission.

    With ``until`` the events run up to that simulated time and ``jobs`` is ignored; the first events
    are the same as without it."""
    rnd = random.Random(seed)
    t, job, events = 0.0, 0, []
    while until is not None or job < jobs:
        t += rnd.expovariate(arrival_rate)
        if until is not None and t > until:
            break
        if rnd.random() < 0.6:
            events.append((t, [(job, rnd.lognormvariate(0.5, 0.8))]))
            job += 1
        else:
            events.append((t, []))
    return events


# -- timed remote driver -------------------------------------------------------------------------

@dataclass
class CallStats:
    calls: int = 0
    waited_s: float = 0.0     # wall time the client waited for the answers
    service_s: float = 0.0    # time the service spent in the simulator (Result.service_seconds)

    def overhead_us_per_call(self) -> float:
        return (self.waited_s - self.service_s) / self.calls * 1e6 if self.calls else math.nan


class TimedRemoteDriver(RemoteFmi3Driver):
    """RemoteFmi3Driver that adds up calls, waiting time and service time."""

    def __init__(self, endpoint: str, stats: CallStats, timeout_s: float = 600.0) -> None:
        super().__init__(endpoint, timeout_s)
        self.stats = stats

    def _call(self, name: str, **call):
        t0 = time.perf_counter()
        r = super()._call(name, **call)
        self.stats.waited_s += time.perf_counter() - t0
        self.stats.service_s += r.service_seconds
        self.stats.calls += 1
        return r


# -- one run -------------------------------------------------------------------------------------

@dataclass
class RunResult:
    fingerprint: str
    completions: int
    final_clock: float
    instances: int
    stats: CallStats = field(default_factory=CallStats)
    wall_s: float = 0.0
    startup_s: float = 0.0    # lease and instantiation of the first instance

    def wall_per_sim_second(self) -> float:
        """Wall time after the start-up per simulated second."""
        return (self.wall_s - self.startup_s) / self.final_clock if self.final_clock > 0 else math.nan


Opener = Callable[[], tuple[Driver, Callable[[], None]]]


def run(open_instance: Opener, events, rate: float, migrate: bool,
        env: dict[str, str] | None = None) -> RunResult:
    """Replays ``events`` on instances from ``open_instance`` (driver, release)."""
    t0 = time.perf_counter()
    digest = hashlib.sha256()
    count = 0
    instances = 1
    driver, release = open_instance()
    session = ProfileSession(driver, 2)
    try:
        session.open(rate, env or {})
        startup = time.perf_counter() - t0
        half = len(events) // 2 if migrate else -1

        def record(outcome) -> None:
            nonlocal count
            for c in outcome.completions:
                digest.update(f"{c.job_id} {c.time.hex()} {c.queue_length}\n".encode())
                count += 1

        for i, (t, jobs) in enumerate(events):
            if i == half:
                # save the state, give the slot back, then take a new one (works with one slot, too)
                state = session.get_state()                 # getSerializedFMUState (MLPSRS1)
                session.close()
                release()
                release = lambda: None                      # noqa: E731 (nothing held right now)
                driver, release = open_instance()           # a second slot, possibly another host
                session = ProfileSession(driver, 2)
                session.open(rate, env or {})
                session.set_state(state)                    # setSerializedFMUState
                instances += 1
            record(session.step(t, jobs))
        # drain: advance to the next completion until the queue is empty
        nxt = session.observe().next_completion
        while math.isfinite(nxt):
            if nxt <= session.clock:
                raise DriverError(f"no progress at t={session.clock!r} (next completion {nxt!r})")
            record(session.step(nxt))
            nxt = session.observe().next_completion
        clock = session.clock
    finally:
        session.close()
        release()
    digest.update(f"clock {clock.hex()}\n".encode())
    return RunResult(digest.hexdigest(), count, clock, instances, wall_s=time.perf_counter() - t0,
                     startup_s=startup)


def remote_opener(args, stats: CallStats) -> Opener:
    def open_instance():
        if args.endpoint:
            return TimedRemoteDriver(args.endpoint, stats), (lambda: None)
        lease = HubLease(args.hub, args.level, args.run, args.wait)
        return TimedRemoteDriver(lease.endpoint, stats), lease.release
    return open_instance


def reference_opener() -> Opener:
    return lambda: (ReferenceQueueingDriver(), lambda: None)


# -- command line --------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--hub", help="hub base URL, e.g. http://127.0.0.1:8090")
    where.add_argument("--endpoint", help="service address host:port, without the hub")
    ap.add_argument("--level", default="coarse", help="service (level) to lease from the hub")
    ap.add_argument("--run", default=f"example-client-{os.getpid()}", help="name of the client at the hub")
    ap.add_argument("--wait", type=float, default=600.0, help="seconds to wait for a slot")
    ap.add_argument("--jobs", type=int, default=300)
    ap.add_argument("--until", type=float, help="simulated seconds to replay (instead of --jobs)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--rate", type=float, default=1.0, help="processing rate of the resource")
    ap.add_argument("--no-migrate", action="store_true", help="stay on one instance")
    ap.add_argument("--check", choices=["reference", "repeat", "none"], default="reference")
    ap.add_argument("--json", help="write the result to this file")
    args = ap.parse_args(argv)

    events = workload(args.seed, args.jobs, until=args.until)
    migrate = not args.no_migrate
    try:
        stats = CallStats()
        result = run(remote_opener(args, stats), events, args.rate, migrate)
        result.stats = stats
        other = None
        if args.check == "reference":
            other = run(reference_opener(), events, args.rate, migrate)
        elif args.check == "repeat":
            other = run(remote_opener(args, CallStats()), events, args.rate, migrate)
    except DriverError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    target = args.endpoint or f"{args.level} via {args.hub}"
    s = result.stats
    print(f"service       {target}")
    size = f"until t = {args.until:g} s" if args.until is not None else f"{args.jobs} jobs"
    print(f"workload      {size}, {len(events)} events, seed {args.seed}, "
          f"{'state moved to a second instance halfway' if migrate else 'one instance'}")
    print(f"completions   {result.completions}, final clock {result.final_clock:.6f}")
    print(f"fingerprint   {result.fingerprint}")
    print(f"remote calls  {s.calls}; waited {s.waited_s:.3f} s, in the simulator {s.service_s:.3f} s, "
          f"overhead {s.overhead_us_per_call():.0f} us per call")
    print(f"timing        start-up {result.startup_s:.3f} s, then {1e3 * result.wall_per_sim_second():.3f} ms "
          f"wall time per simulated second")
    ok = True
    if other is not None:
        ok = other.fingerprint == result.fingerprint
        print(f"check         {args.check}: {other.fingerprint} -> "
              f"{'byte-identical' if ok else 'DIFFERENT'}")
    if args.json:
        out = {"service": target, "jobs": args.jobs, "until": args.until, "seed": args.seed, "migrate": migrate,
               "result": asdict(result), "wallPerSimS": result.wall_per_sim_second(),
               "overheadUsPerCall": s.overhead_us_per_call(), "check": args.check,
               "checkFingerprint": other.fingerprint if other else None, "identical": ok}
        Path(args.json).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
