#!/usr/bin/env python3
"""Bench of the simulator services with the example client (E70): timing per service, one run at a time.

For every service (level) and every horizon, the client (``fmi_client.py``) replays the seeded workload
on one instance leased from the hub (``--no-migrate``, no check) for seeds 1..N, and records the start-up
(lease and instantiation), the wall time per simulated second after it, and the overhead per round trip
(time waited minus time spent in the simulator, per remote call). Then one check run per service moves the
FMU state to a second instance halfway and compares the fingerprint: with the local reference driver for
``coarse``, with a second run over the service for the others.

    python3 client_bench.py --hub http://127.0.0.1:8090 --out DIR [--seeds 5] [--until 200 --until 2000]
                            [--quick] [LEVEL ...]

Writes into DIR one JSON per run (``<level>-u<until>-s<seed>.json``, ``<level>-check.json``),
``summary.json`` (medians per service) and ``table.md``. On the server ``deploy/server/client-bench.sh``
runs it in a container of the sim-coarse image inside the network namespace of the stack, in measurement
mode. Exit code 0 when every run succeeded and every check is byte-identical, 1 when a check differs, 2 when
a run failed.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fmi_client  # noqa: E402

LEVELS = ("coarse", "detailed", "dramsys", "renode", "gem5")
#: services the client can drive: queueing resources behind the FMI 3.0 profile
KNOWN = LEVELS + ("renode_dramsys",)
CHECK_JOBS = 300

#: (level, stats) -> opener of instances; default: leases from the hub
OpenerFactory = Callable[[str, fmi_client.CallStats], fmi_client.Opener]


def hub_openers(hub: str, run: str, wait: float) -> OpenerFactory:
    def factory(level: str, stats: fmi_client.CallStats) -> fmi_client.Opener:
        args = SimpleNamespace(endpoint=None, hub=hub, level=level, run=run, wait=wait)
        return fmi_client.remote_opener(args, stats)
    return factory


def _median(xs: Iterable[float]) -> float | None:
    xs = [x for x in xs if x == x]          # without NaN
    return statistics.median(xs) if xs else None


def one(factory: OpenerFactory, level: str, seed: int, until: float, rate: float) -> dict:
    events = fmi_client.workload(seed, 0, until=until)
    stats = fmi_client.CallStats()
    r = fmi_client.run(factory(level, stats), events, rate, migrate=False)
    r.stats = stats
    return {"level": level, "seed": seed, "until": until, "events": len(events), "result": asdict(r),
            "startupS": r.startup_s, "wallPerSimS": r.wall_per_sim_second(),
            "overheadUsPerCall": stats.overhead_us_per_call()}


def check(factory: OpenerFactory, level: str, rate: float) -> dict:
    events = fmi_client.workload(1, CHECK_JOBS)
    r = fmi_client.run(factory(level, fmi_client.CallStats()), events, rate, migrate=True)
    if level == "coarse":
        kind, other = "reference", fmi_client.run(fmi_client.reference_opener(), events, rate, migrate=True)
    else:
        kind, other = "repeat", fmi_client.run(factory(level, fmi_client.CallStats()), events, rate, migrate=True)
    return {"level": level, "check": kind, "jobs": CHECK_JOBS, "instances": r.instances,
            "fingerprint": r.fingerprint, "checkFingerprint": other.fingerprint,
            "identical": r.fingerprint == other.fingerprint}


def summarize(runs: list[dict], checks: dict[str, dict], errors: list[dict],
              levels: list[str], untils: list[float]) -> dict:
    out: dict = {"services": {}, "errors": errors}
    for lv in levels:
        mine = [r for r in runs if r["level"] == lv]
        out["services"][lv] = {
            "runs": len(mine),
            "startupS": _median(r["startupS"] for r in mine),
            "wallPerSimS": {f"{u:g}": _median(r["wallPerSimS"] for r in mine if r["until"] == u) for u in untils},
            "overheadUsPerCall": _median(r["overheadUsPerCall"] for r in mine),
            "calls": _median(r["result"]["stats"]["calls"] for r in mine),
            "check": checks.get(lv),
        }
    return out


def table(summary: dict, untils: list[float]) -> str:
    def ms(x):
        return "--" if x is None else f"{1e3 * x:.1f} ms"

    head = ["Service"] + [f"Wall per sim. s ({u:g} s)" for u in untils] + \
           ["Start-up", "Overhead per round trip", "Check"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for lv, s in summary["services"].items():
        c = s["check"]
        chk = "--" if not c else f"{c['check']}: {'identical' if c['identical'] else 'DIFFERENT'}"
        row = [lv] + [ms(s["wallPerSimS"][f"{u:g}"]) for u in untils] + \
              ["--" if s["startupS"] is None else f"{s['startupS']:.1f} s",
               "--" if s["overheadUsPerCall"] is None else f"{s['overheadUsPerCall']:.0f} us", chk]
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines) + "\n"


def bench(factory: OpenerFactory, out: Path, levels: list[str], seeds: int, untils: list[float],
          rate: float = 1.0, log=print) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    runs, checks, errors = [], {}, []
    for lv in levels:
        for u in untils:
            for seed in range(1, seeds + 1):
                try:
                    r = one(factory, lv, seed, u, rate)
                except Exception as e:  # noqa: BLE001 - recorded, the bench goes on with the next run
                    errors.append({"level": lv, "until": u, "seed": seed, "error": f"{type(e).__name__}: {e}"})
                    log(f"{lv} until {u:g} seed {seed}: FAILED {e}")
                    continue
                runs.append(r)
                (out / f"{lv}-u{u:g}-s{seed}.json").write_text(json.dumps(r, indent=2) + "\n", encoding="utf-8")
                log(f"{lv} until {u:g} seed {seed}: start-up {r['startupS']:.2f} s, "
                    f"{1e3 * r['wallPerSimS']:.2f} ms per sim. s, {r['overheadUsPerCall']:.0f} us per call")
        try:
            c = check(factory, lv, rate)
            checks[lv] = c
            (out / f"{lv}-check.json").write_text(json.dumps(c, indent=2) + "\n", encoding="utf-8")
            log(f"{lv} check {c['check']}: {'identical' if c['identical'] else 'DIFFERENT'}")
        except Exception as e:  # noqa: BLE001
            errors.append({"level": lv, "check": True, "error": f"{type(e).__name__}: {e}"})
            log(f"{lv} check: FAILED {e}")
    summary = summarize(runs, checks, errors, levels, untils)
    summary["parameters"] = {"levels": levels, "seeds": seeds, "until": untils, "rate": rate,
                             "checkJobs": CHECK_JOBS, "workload": "fmi_client.workload (seeded, until)"}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out / "table.md").write_text(table(summary, untils), encoding="utf-8")
    return summary


def environment(hub: str) -> dict:
    cpu = None
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return {"revision": os.environ.get("MLPS_REVISION"), "hub": hub, "cpu": cpu, "cores": os.cpu_count(),
            "python": platform.python_version(), "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--hub", required=True, help="hub base URL, e.g. http://127.0.0.1:8090")
    ap.add_argument("--out", required=True, help="result folder")
    ap.add_argument("--seeds", type=int, default=5, help="seeds 1..N per service and horizon")
    ap.add_argument("--until", type=float, action="append",
                    help="simulated seconds, repeatable (default: 200 and 2000)")
    ap.add_argument("--quick", action="store_true", help="smoke run: one seed, 20 simulated seconds")
    ap.add_argument("--wait", type=float, default=600.0, help="seconds to wait for a slot")
    ap.add_argument("levels", nargs="*", help=f"services (default: {' '.join(LEVELS)})")
    a = ap.parse_args(argv)
    levels = a.levels or list(LEVELS)
    bad = [lv for lv in levels if lv not in KNOWN]
    if bad:
        print(f"unknown services {bad} (known: {', '.join(KNOWN)})", file=sys.stderr)
        return 2
    seeds, untils = (1, [20.0]) if a.quick else (a.seeds, a.until or [200.0, 2000.0])
    if not 1 <= seeds <= 20 or not all(0 < u <= 20000 for u in untils):
        print("seeds: 1 to 20; until: above 0 and at most 20000 simulated seconds", file=sys.stderr)
        return 2
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "environment.json").write_text(json.dumps(environment(a.hub), indent=2) + "\n", encoding="utf-8")
    run_label = f"client-bench-{os.getpid()}"
    summary = bench(hub_openers(a.hub, run_label, a.wait), out, levels, seeds, untils,
                    log=lambda m: print(m, flush=True))
    print(table(summary, untils), end="")
    if summary["errors"]:
        return 2
    return 0 if all(c["identical"] for c in (s["check"] for s in summary["services"].values()) if c) else 1


if __name__ == "__main__":
    sys.exit(main())
