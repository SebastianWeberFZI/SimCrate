"""Simulator hub: bundles the simulator services and assigns their slots to runs.

At start and at every switch, a run requests a slot for the target level
(lease) and returns the slot of the source level once its state has been
taken over (E14). If no slot is free, the request waits in the queue of its
level (FIFO); simulation time stands still meanwhile, results do not change.

Admission by resources (X22, E53; ``--admission resources``): the orchestrator also requests one
lease of the pseudo-level ``engine`` per run before it starts the engine. The hub grants it when
the memory of the run (engine plus its largest session, learned per level, E52) fits into what
the host has left and the cores fit, and orders all waiting requests by response ratio
(waiting time + expected duration) / expected duration; the first request that does not fit
holds its resources, so that many small runs cannot starve a large one. Slots stay upper bounds.

REST (JSON) under /api/v1:

    GET    info
    GET    simulators                 instances: level, endpoint, slots, occupancy, reachability
    PUT    simulators/{name}          create/change an instance {level, endpoint, slots?, resolves?, cost?, description?}
    DELETE simulators/{name}
    GET    status                     overview: slots/busy/queued per level, leases with remaining time,
                                      resources (X22): host, use per level, learned profile per session
    POST   leases                     {level, run, wait?, t?, simEnd?, runStarted?} -> 200 granted | 202 queued
                                      level "engine" (X22): one per run from the orchestrator, with
                                      config?, levels?, startLevel?, max? (its run limit, 0 = none)
    GET    leases/{id}?wait=s         state; with wait, wait up to s seconds for the grant
    PUT    leases/{id}                heartbeat and progress {t?, simEnd?, runStarted?, usage?}
                                      (usage of an engine lease: {cpuS, rssMB} of the engine process)
    DELETE leases/{id}                release, or withdraw the request

A lease without heartbeat (GET/PUT) expires after ``--ttl`` seconds
(crashed run). The hub checks reachability via gRPC Describe.

    mlps-hub --data /data --port 8090
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

LOG = logging.getLogger("mlps_hub")
VERSION = "1.0.0"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
ENDPOINT_RE = re.compile(r"^[A-Za-z0-9.\-]+:\d{1,5}$")

#: built-in instances of the stack (Compose services in one network namespace); resolves and cost
#: describe each level (cost: relative wall time per simulated second, coarse = 1)
DEFAULT_REGISTRY: list[dict[str, Any]] = [
    {"name": "coarse", "level": "coarse", "endpoint": "localhost:50051", "resolves": ["throughput"], "cost": 1,
     "description": "MlpsQueueingRs (Processor Sharing, optional EWMA)"},
    {"name": "detailed", "level": "detailed", "endpoint": "localhost:50052", "resolves": ["throughput", "contention"],
     "cost": 1.3, "description": "SlingshotRs (Slingshot resource simulation)"},
    {"name": "renode", "level": "renode", "endpoint": "localhost:50053",
     "resolves": ["throughput", "contention", "microarchitecture"], "cost": 21,
     "description": "RenodeRs (instruction-accurate timing in Renode)"},
    {"name": "dramsys", "level": "dramsys", "endpoint": "localhost:50054",
     "resolves": ["throughput", "contention", "memory"], "cost": 1.7, "description": "DramsysRs (DRAMSys, SystemC-TLM)"},
    {"name": "gem5", "level": "gem5", "endpoint": "localhost:50055",
     "resolves": ["throughput", "contention", "microarchitecture", "memory"], "cost": 46,
     "description": "Gem5Rs (gem5, cycle-approximate)"},
    {"name": "renode_dramsys", "level": "renode_dramsys", "endpoint": "localhost:50057",
     "resolves": ["throughput", "contention", "microarchitecture"], "cost": 22.7, "parts": ["renode", "dramsys"],
     "description": "Composite behind one interface (X21): renode serves the jobs, dramsys observes them (energy)"},
]
#: built-in entries a registry file without "defaults" already knew (before X21): a file only gets the
#: built-in entries added later, once - an entry the user removed stays removed
LEGACY_DEFAULTS = ("coarse", "detailed", "renode", "dramsys", "gem5")
#: built-in entries renamed since: a level name must be a name of the policy language (letters,
#: digits, _; goalPredicate model.in(...), D92) - "renode-dramsys" of X21 broke every goal resolution
#: that admitted the composite
RENAMED_DEFAULTS = {"renode-dramsys": "renode_dramsys"}

#: X22 (E53): pseudo-level of the engine processes - one lease per run, requested by the orchestrator
ENGINE = "engine"
#: X22: wall seconds per simulated second on coarse (LR6: detailed 4.3 ms per simulated second, 1.3 x
#: coarse); a level without a measured pace is expected to take this times its cost
PACE_COARSE = 0.0033
#: X22: expected duration of a request without simEnd
DEFAULT_EXPECTED_S = 600.0
#: X22: memory (MB) and cores of one session until the hub has learned the level (profile, E52); a
#: composite adds its parts. From the overview on the server, 2026-10-22 (docs/OPERATIONS.md), rounded
#: up: peak memory and about the mean cores plus a margin.
DEFAULT_NEEDS: dict[str, tuple[float, float]] = {
    ENGINE: (500.0, 0.8), "coarse": (80.0, 0.6), "detailed": (350.0, 0.5), "renode": (600.0, 1.2),
    "dramsys": (200.0, 0.3), "gem5": (250.0, 1.0), "renode_dramsys": (100.0, 0.3)}
DEFAULT_NEED = (1000.0, 1.0)
#: X22: readings before the learned profile replaces DEFAULT_NEEDS
MIN_SAMPLES = 3
#: E54: share of the host's CPU time busy (incl. steal) from which the host counts as saturated: what a
#: process uses then is what it got, not what it needs, and the cores per session are not learned
SATURATED_BUSY = 0.9
ADMISSION_MODES = ("slots", "resources")


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(s: Any) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class HubError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Worker:
    """X22 (E54): a further process of an instance's sim host (workers 1 .. N-1; worker 0 is the
    instance's own endpoint). Learned from its Describe (``mlps.workers``), never saved."""
    endpoint: str
    reachable: bool | None = None     # None: not checked yet (gets no session before)
    reported_slots: int | None = None
    sessions: int | None = None
    checked: float | None = None
    error: str | None = None
    resources: dict[str, Any] | None = None

    def capacity(self) -> int:
        return self.reported_slots if self.reported_slots and self.reported_slots > 0 else 1

    def slot_limit(self) -> int | None:
        """Slots of the process: None if it reports 0 (unlimited), 1 if it reports none."""
        if self.reported_slots == 0:
            return None
        return self.reported_slots if self.reported_slots and self.reported_slots > 0 else 1

    def view(self) -> dict[str, Any]:
        out: dict[str, Any] = {"endpoint": self.endpoint, "reachable": self.reachable, "checked": _iso(self.checked)}
        if self.reported_slots is not None:
            out["slots"] = self.reported_slots
        if self.sessions is not None:
            out["sessions"] = self.sessions
        if self.error:
            out["error"] = self.error
        return out


@dataclass
class Instance:
    name: str
    level: str
    endpoint: str
    slots: int | None = None          # None: what the service reports (Describe), else 1
    resolves: list[str] = field(default_factory=list)
    cost: float | None = None
    description: str = ""
    #: X21: levels whose slots a composite needs for its parts (the hub grants it only with free part slots)
    parts: list[str] = field(default_factory=list)
    # from the health check
    reachable: bool | None = None     # None: not checked yet
    reported_slots: int | None = None
    sessions: int | None = None
    info: dict[str, Any] = field(default_factory=dict)
    checked: float | None = None
    #: X22: resource use reported by the service (sessions, sim host, host), with cores per session
    resources: dict[str, Any] | None = None
    #: X22 (E54): the further processes of the sim host (from Describe, mlps.workers)
    workers: list[Worker] = field(default_factory=list)

    def own_capacity(self) -> int:
        return self.reported_slots if self.reported_slots and self.reported_slots > 0 else 1

    def own_slot_limit(self) -> int | None:
        if self.reported_slots == 0:
            return None
        return self.own_capacity()

    def capacity(self) -> int:
        if self.slots is not None:
            return max(0, self.slots)
        return self.own_capacity() + sum(w.capacity() for w in self.workers if w.reachable)

    def all_resources(self) -> dict[str, Any] | None:
        """X22: the reports of all processes as one (sessions of every worker; the sim host and host of
        worker 0, the workers' sim hosts under simhost.workers)."""
        reports = [r for r in [self.resources] + [w.resources for w in self.workers] if r]
        if not reports:
            return None
        if len(reports) == 1 and not self.workers:
            return reports[0]
        sessions = [sess for r in reports for sess in (r.get("sessions") or []) if isinstance(sess, dict)]
        main = self.resources or {}
        simhost = dict(main.get("simhost") or {})
        if self.workers:
            simhost["workers"] = [w.resources.get("simhost", {}) if w.resources else {} for w in self.workers]
        return {"sessions": sessions, "simhost": simhost, "host": main.get("host") or reports[0].get("host", {})}

    def config(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "level": self.level, "endpoint": self.endpoint}
        if self.slots is not None:
            out["slots"] = self.slots
        if self.resolves:
            out["resolves"] = list(self.resolves)
        if self.cost is not None:
            out["cost"] = self.cost
        if self.description:
            out["description"] = self.description
        if self.parts:
            out["parts"] = list(self.parts)
        return out

    @staticmethod
    def from_config(d: dict[str, Any]) -> "Instance":
        name = str(d.get("name") or d.get("level") or "")
        level = str(d.get("level") or name)
        endpoint = str(d.get("endpoint") or "")
        if not NAME_RE.match(name) or not NAME_RE.match(level):
            raise HubError(400, "name/level: lowercase letters, digits, . _ - (up to 64 characters)")
        if not ENDPOINT_RE.match(endpoint):
            raise HubError(400, "endpoint must be host:port")
        slots = d.get("slots")
        if slots is not None and (not isinstance(slots, int) or isinstance(slots, bool) or slots < 0):
            raise HubError(400, "slots must be an integer >= 0 (0 = blocked)")
        resolves = d.get("resolves") or []
        if not isinstance(resolves, list):
            raise HubError(400, "resolves must be a list")
        cost = d.get("cost")
        if cost is not None and not isinstance(cost, (int, float)):
            raise HubError(400, "cost must be a number")
        parts = d.get("parts") or []
        if not isinstance(parts, list) or not all(isinstance(p, str) and NAME_RE.match(p) for p in parts):
            raise HubError(400, "parts must be a list of levels")
        return Instance(name=name, level=level, endpoint=endpoint, slots=slots, resolves=[str(r) for r in resolves],
                        cost=cost, description=str(d.get("description") or ""), parts=[str(p) for p in parts])


@dataclass
class Lease:
    id: str
    level: str
    run: str
    requested: float
    state: str = "queued"             # queued | granted | released | expired | cancelled
    instance: str | None = None
    endpoint: str | None = None
    granted: float | None = None
    ended: float | None = None
    last_seen: float = 0.0
    t: float | None = None
    sim_end: float | None = None
    run_started: float | None = None
    #: X22: engine leases - configuration, levels the run may use, start level, process usage
    config: str | None = None
    levels: list[str] | None = None
    start_level: str | None = None
    usage: dict[str, Any] | None = None
    #: X22: functional level of the run (held beside the timing level for the whole run)
    functional: str | None = None
    #: X22: levels for which the run of an engine lease has had a lease granted (start slot taken)
    got: set[str] = field(default_factory=set)
    #: X22: simulation time and wall clock from which the pace of the lease is measured
    tg: float | None = None
    wg: float | None = None
    #: E58: key of the request (client's choice); a repeated request with the same key gets this lease
    request: str | None = None
    #: X22: why a queued request waits (slots, runs, memory, cores)
    blocked: str | None = None

    def view(self, now: float, position: int | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id, "level": self.level, "run": self.run, "state": self.state,
            "instance": self.instance, "endpoint": self.endpoint,
            "requested": _iso(self.requested), "granted": _iso(self.granted), "ended": _iso(self.ended),
        }
        if self.level == ENGINE:
            out["kind"] = "engine"
            for key, value in (("config", self.config), ("levels", self.levels), ("startLevel", self.start_level),
                               ("usage", self.usage)):
                if value is not None:
                    out[key] = value
        if self.state == "queued" and self.blocked:
            out["blocked"] = self.blocked
        start = self.granted or self.ended or now
        out["waitedS"] = round(max(0.0, start - self.requested), 3)
        if self.granted is not None:
            out["heldS"] = round(max(0.0, (self.ended or now) - self.granted), 3)
        if position is not None:
            out["position"] = position
        if self.t is not None:
            out["t"] = self.t
        if self.sim_end:
            out["simEnd"] = self.sim_end
            if self.t is not None:
                out["progress"] = max(0.0, min(1.0, self.t / self.sim_end))
        eta = self.eta(now)
        if eta is not None:
            out["etaS"] = round(eta, 1)
        return out

    def eta(self, now: float) -> float | None:
        """Remaining duration of the run, extrapolated from the pace so far (simulation time per second)."""
        if self.state != "granted" or not self.t or not self.sim_end or self.run_started is None:
            return None
        elapsed = now - self.run_started
        if elapsed <= 0 or self.t <= 0:
            return None
        return max(0.0, elapsed * (self.sim_end - self.t) / self.t)


Checker = Callable[[str, float], dict[str, Any]]


def grpc_describe(endpoint: str, timeout: float) -> dict[str, Any]:
    """Describe of a Sim-Host; raises if it is unreachable."""
    import grpc

    from mlps.simulator.v1 import simulator_pb2 as pb
    from mlps.simulator.v1 import simulator_pb2_grpc as pb_grpc

    with grpc.insecure_channel(endpoint) as channel:
        info = pb_grpc.ResourceSimulatorStub(channel).Describe(pb.DescribeRequest(), timeout=timeout)
    return {"name": info.name, "suggestedLevel": info.suggested_level, "driver": info.driver,
            "apiVersion": info.api_version, "properties": dict(info.properties)}


class Hub:
    """State and allocation; thread-safe via a condition."""

    def __init__(self, registry_file: Path | None = None, ttl: float = 60.0,
                 checker: Checker | None = grpc_describe, clock: Callable[[], float] = time.time,
                 catalog: Any = None, admission: str = "slots", mem_margin_mb: float = 1024.0,
                 cpu_factor: float = 1.0, host: Callable[[], dict[str, Any]] | None = None,
                 max_wait_s: float = 1800.0, saturation: bool = False) -> None:
        if admission not in ADMISSION_MODES:
            raise ValueError(f"admission must be one of {ADMISSION_MODES}: {admission}")
        #: X22 (E53): "slots" (E14: FIFO per level, slots decide) or "resources"
        self.admission = admission
        self.mem_margin_mb = float(mem_margin_mb)
        self.cpu_factor = float(cpu_factor)
        #: X22: a request waiting longer than this goes first (bound for the response ratio; 0 = none)
        self.max_wait_s = float(max_wait_s)
        self._host_reader = host
        self._host_cache: tuple[float, dict[str, Any]] | None = None
        #: X22: run limit of the orchestrator (from its engine leases; 0 = none)
        self.engine_max = 0
        #: X22: learned pace (wall seconds per simulated second) per level and per configuration
        self.pace: dict[str, float] = {}
        self.pace_config: dict[str, float] = {}
        #: X22: the waiting request that holds its resources until it is granted (sticky reservation)
        self.reserved_id: str | None = None
        #: X22: start of the hub; for one TTL the runs still computing re-register (no progress rule)
        self.started_at = clock()
        self.registry_file = registry_file
        self.catalog = catalog            # optional provider of level attributes (level_attributes()) or None
        self.ttl = ttl
        self.checker = checker
        self.clock = clock
        self.cond = threading.Condition()
        self.instances: dict[str, Instance] = {}
        self.leases: dict[str, Lease] = {}
        self.queues: dict[str, deque[str]] = {}
        self.recent: deque[Lease] = deque(maxlen=50)
        #: X22: learned resource need per level and the last CPU reading per (instance, slot)
        self.profiles: dict[str, dict[str, Any]] = {}
        self._cpu_prev: dict[tuple[str, Any], tuple[float, float]] = {}
        #: E54: the last cores per child session of a sim host process's own relaying, per (instance, process)
        self._relay: dict[tuple[str, str], float] = {}
        #: E54: the host's CPU counters at the last health check and the shares since the one before;
        #: with saturation=False (tests without a host of their own) they are not read
        self.saturation = saturation
        self._cpu_host_prev: dict[str, Any] | None = None
        self.host_cpu: dict[str, Any] = {}
        self._load_registry()

    # -- Registry --------------------------------------------------------

    def _load_registry(self) -> None:
        entries = DEFAULT_REGISTRY
        self.known_defaults = {e["name"] for e in DEFAULT_REGISTRY}
        if self.registry_file and self.registry_file.exists():
            doc = json.loads(self.registry_file.read_text(encoding="utf-8"))
            entries = list(doc.get("simulators", []))
            known = set(doc.get("defaults", LEGACY_DEFAULTS))
            for old, new in RENAMED_DEFAULTS.items():   # a renamed built-in entry: known under both names
                if old in known:
                    known.add(new)
            for e in entries:   # a built-in entry under its old name gets the new one (its level too)
                new = RENAMED_DEFAULTS.get(str(e.get("name")))
                if new and not any(x.get("name") == new for x in entries):
                    LOG.info("Simulator %s renamed to %s", e["name"], new)
                    if e.get("level") == e["name"]:
                        e["level"] = new
                    e["name"] = new
            names = {e.get("name") for e in entries}
            for e in DEFAULT_REGISTRY:   # X21: a built-in entry added since the file was written (once)
                if e["name"] not in known and e["name"] not in names:
                    LOG.info("New built-in simulator %s (%s) added to the registry", e["name"], e["endpoint"])
                    entries.append(dict(e))
            self.known_defaults = known | {e["name"] for e in DEFAULT_REGISTRY}
        attrs = self.registry_attributes()
        for e in entries:
            inst = Instance.from_config(e)
            self._drop_registry_fields(inst, attrs)   # E49: older files still carry them - the registry wins
            self.instances[inst.name] = inst
        self._save_registry()

    def registry_attributes(self) -> dict[str, dict[str, Any]]:
        """E49: resolves and cost per level from an attached catalog ({} without one)."""
        if self.catalog is None:
            return {}
        try:
            return self.catalog.level_attributes()
        except Exception:  # noqa: BLE001 - a catalog without level_attributes
            return {}

    def effective(self, inst: Instance, attrs: dict[str, dict[str, Any]] | None = None) -> tuple[list[str], Any, str]:
        """resolves, cost and their source of an instance (E49): what the registry states for the level
        wins field by field; a field it leaves open (cost None, no resolves) keeps the instance's value.
        Source: "registry" (both from it), "instance" (neither), "registry+instance"."""
        attrs = self.registry_attributes() if attrs is None else attrs
        reg = attrs.get(inst.level) or {}
        reg_resolves, reg_cost = list(reg.get("resolves") or []), reg.get("cost")
        resolves = reg_resolves or list(inst.resolves)
        cost = reg_cost if reg_cost is not None else inst.cost
        from_reg = (bool(reg_resolves), reg_cost is not None)
        source = "registry" if all(from_reg) else "instance" if not any(from_reg) else "registry+instance"
        return resolves, cost, source

    @staticmethod
    def _drop_registry_fields(inst: Instance, attrs: dict[str, dict[str, Any]]) -> None:
        """E49: forget what the registry states for the level, so that there is no second copy."""
        reg = attrs.get(inst.level) or {}
        if reg.get("resolves"):
            inst.resolves = []
        if reg.get("cost") is not None:
            inst.cost = None

    def _save_registry(self) -> None:
        if not self.registry_file:
            return
        self.registry_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.registry_file.with_suffix(".tmp")
        attrs = self.registry_attributes()
        configs = []
        for i in self.instances.values():
            c = i.config()
            reg = attrs.get(i.level) or {}
            if reg.get("resolves"):    # E49: the registry is the source, do not keep a second copy
                c.pop("resolves", None)
            if reg.get("cost") is not None:
                c.pop("cost", None)
            configs.append(c)
        doc = {"simulators": configs, "defaults": sorted(getattr(self, "known_defaults", ()))}
        tmp.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.registry_file)

    def put_instance(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        inst = Instance.from_config({**body, "name": name})
        self._drop_registry_fields(inst, self.registry_attributes())   # E49: ignored where the registry states it
        with self.cond:
            old = self.instances.get(name)
            if old and (old.level != inst.level or old.endpoint != inst.endpoint) and self._busy(name):
                raise HubError(409, f"Instance {name} is busy; change level/endpoint only after release")
            if old and old.endpoint == inst.endpoint:
                inst.reachable, inst.reported_slots, inst.sessions = old.reachable, old.reported_slots, old.sessions
                inst.info, inst.checked, inst.workers = old.info, old.checked, old.workers
            elif old:   # another endpoint: the CPU readings of the old processes no longer apply
                for key in [k for k in self._cpu_prev if k[0] == name]:
                    del self._cpu_prev[key]
                for key in [k for k in self._relay if k[0] == name]:
                    del self._relay[key]
            self.instances[name] = inst
            self._save_registry()
            self._dispatch()
            return self._instance_view(inst)

    def delete_instance(self, name: str) -> None:
        with self.cond:
            if name not in self.instances:
                raise HubError(404, f"Unknown instance {name}")
            if self._busy(name):
                raise HubError(409, f"Instance {name} is busy")
            del self.instances[name]
            for key in [k for k in self._cpu_prev if k[0] == name]:   # X22
                del self._cpu_prev[key]
            for key in [k for k in self._relay if k[0] == name]:
                del self._relay[key]
            self._save_registry()

    # -- Health ------------------------------------------------------------

    def check_health(self, timeout: float = 1.0) -> None:
        """Describe every instance and each of its workers; workers an instance names for the first
        time are checked right away, so that they can take sessions from this round on."""
        if self.checker is None:
            return
        with self.cond:
            targets = [(i.name, i.endpoint, False) for i in self.instances.values()]
            targets += [(i.name, w.endpoint, True) for i in self.instances.values() for w in i.workers]
        self._read_host_cpu()
        for _ in range(2):
            fresh = self._check(targets, timeout)
            if not fresh:
                break
            targets = fresh
        with self.cond:
            self._dispatch()

    def _read_host_cpu(self) -> None:
        """E54: busy and steal share of the host's CPU time since the last health check."""
        if not self.saturation:
            return
        try:
            if self._host_reader is not None:
                host = self._host_reader()
            else:
                from . import resources
                host = resources.host()
        except Exception:  # noqa: BLE001 - information only
            return
        cpu = host.get("cpu") if isinstance(host, dict) else None
        if not isinstance(cpu, dict) or not all(isinstance(cpu.get(k), (int, float)) for k in ("busyS", "totalS")):
            return
        prev, self._cpu_host_prev = self._cpu_host_prev, dict(cpu)
        if prev is None or cpu["totalS"] <= prev["totalS"]:
            return
        dt = cpu["totalS"] - prev["totalS"]
        busy = (cpu["busyS"] - prev["busyS"]) / dt
        steal = (float(cpu.get("stealS") or 0.0) - float(prev.get("stealS") or 0.0)) / dt
        with self.cond:
            self.host_cpu = {"busy": round(max(0.0, min(1.0, busy)), 3), "steal": round(max(0.0, steal), 3),
                             "saturated": busy >= SATURATED_BUSY, "t": _iso(self.clock())}

    def _saturated(self) -> bool:
        return bool(self.host_cpu.get("saturated"))

    def _check(self, targets: list[tuple[str, str, bool]], timeout: float) -> list[tuple[str, str, bool]]:
        results: list[tuple[str, str, bool, bool, dict[str, Any]]] = []
        for name, endpoint, is_worker in targets:
            try:
                results.append((name, endpoint, is_worker, True, self.checker(endpoint, timeout)))
            except Exception as e:  # noqa: BLE001 - any failure means "unreachable"
                results.append((name, endpoint, is_worker, False, {"error": str(e).splitlines()[0][:200]}))
        fresh: list[tuple[str, str, bool]] = []
        with self.cond:
            now = self.clock()
            for name, endpoint, is_worker, ok, info in results:
                inst = self.instances.get(name)
                if inst is None:
                    continue
                props = info.get("properties", {}) if ok else {}
                if is_worker:
                    pos = next((k for k, w in enumerate(inst.workers) if w.endpoint == endpoint), None)
                    if pos is None:
                        continue
                    worker = inst.workers[pos]
                    expected = f"{pos + 1}/{len(inst.workers) + 1}"
                    if ok and (props.get("mlps.worker") != expected
                               or info.get("name") != (inst.info or {}).get("name")):
                        # E54 review: another service on that port (gRPC binds with SO_REUSEPORT by
                        # default) must not get this instance's sessions
                        ok, info, props = False, {"error": f"{endpoint} answers as {info.get('name')} "
                                                           f"{props.get('mlps.worker')}, not as worker {expected} "
                                                           f"of {inst.name}"}, {}
                    worker.reachable, worker.checked = ok, now
                    worker.error = None if ok else info.get("error")
                    worker.reported_slots = _int_or_none(props.get("slots"))
                    worker.sessions = _int_or_none(props.get("sessions"))
                    worker.resources = self._learn(inst, props.pop("mlps.resources", None), endpoint)
                    continue
                if inst.endpoint != endpoint:
                    continue   # changed meanwhile (put_instance)
                inst.reachable, inst.info, inst.checked = ok, info, now
                inst.reported_slots = _int_or_none(props.get("slots"))
                inst.sessions = _int_or_none(props.get("sessions"))
                inst.resources = self._learn(inst, props.pop("mlps.resources", None), endpoint)
                if ok:
                    fresh += [(name, w.endpoint, True) for w in self._sync_workers(inst, props.get("mlps.workers"))]
        return fresh

    def _sync_workers(self, inst: Instance, raw: Any) -> list[Worker]:
        """X22 (E54): the workers an instance's sim host names (ports on the instance's host); returns
        the new ones. A worker no longer named is dropped (its sessions keep their endpoint)."""
        host = inst.endpoint.rsplit(":", 1)[0]
        ports = []
        for part in str(raw or "").split(","):
            part = part.strip()
            if part.isdigit() and 0 < int(part) < 65536 and f"{host}:{part}" != inst.endpoint:
                ports.append(int(part))
        wanted = [f"{host}:{p}" for p in ports]
        known = {w.endpoint: w for w in inst.workers}
        new = [Worker(endpoint=e) for e in wanted if e not in known]
        dropped = [e for e in known if e not in wanted]
        inst.workers = [known.get(e) or next(w for w in new if w.endpoint == e) for e in wanted]
        if new or dropped:
            LOG.info("Instance %s: %d worker(s) beside %s%s", inst.name, len(inst.workers), inst.endpoint,
                     f" (dropped {', '.join(dropped)})" if dropped else "")
            for key in [k for k in self._cpu_prev if k[0] == inst.name and len(k) > 1 and k[1] in dropped]:
                del self._cpu_prev[key]
            for key in [k for k in self._relay if k[0] == inst.name and k[1] in dropped]:
                del self._relay[key]
        return new

    # -- X22: resources ----------------------------------------------------

    #: weight of a new reading in the cores per session; decay of the memory peak per reading
    CORES_ALPHA = 0.1
    PEAK_DECAY = 0.002

    def _learn(self, inst: Instance, raw: Any, member: str | None = None) -> dict[str, Any] | None:
        """Parse the resource report of a service, add the cores per session since the last reading
        and update the learned profile of the level (EWMA of the cores, decaying peaks).

        A session with its own processes (a Java child, a harness) is measured from them; a new
        session in a slot (another root process) starts a new reading. The sessions of an in-process
        driver (the C FMU of sim-coarse, a composite's coupling) share the sim host process;
        each of them is given an equal share of it, which overestimates the memory of one session
        (the sim host's base memory is counted once per session); a reading in which their number
        changed is skipped. A session whose child has ended is left out. A report that cannot be read
        is ignored (the health check and the dispatch go on).

        E54: a session with its own processes is also given an equal share of the sim host process
        that relays its calls (``relayCores``) - one Python process computes on at most about one
        core, and for a cheap child (Slingshot, DRAMSys) the relaying costs more than the child.
        ``member`` is the endpoint of the process that reported (the instance's own or a worker's)."""
        if not raw:
            return None
        try:
            return self._learn_report(inst, json.loads(raw) if isinstance(raw, str) else dict(raw),
                                      member or inst.endpoint)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            LOG.debug("Resource report of %s not readable: %s", inst.name, e)
            return None

    def _learn_report(self, inst: Instance, res: dict[str, Any], member: str) -> dict[str, Any] | None:
        t = float(res["host"]["t"])
        seen = set()
        sessions = [s for s in (res.get("sessions") or []) if isinstance(s, dict)]
        shared = [s for s in sessions if s.get("inProcess")]
        children = [s for s in sessions if not s.get("inProcess") and s.get("processes")]
        simhost = res.get("simhost") or {}
        relay = None
        if (shared or children) and "cpuS" in simhost:
            key = (inst.name, member, "simhost", "")
            seen.add(key)
            cores = self._rate(key, t, float(simhost["cpuS"]), tag=(len(shared), len(children)))
            if cores is not None and shared:
                share, mem = cores / len(shared), float(simhost.get("rssMB") or 0.0) / len(shared)
                for sess in shared:
                    sess.update(cores=round(share, 3), rssMB=round(mem, 1))
                self._profile(inst.level, share, mem, t, in_process=True)
            elif cores is not None:
                relay = self._relay[(inst.name, member)] = cores / len(children)
            elif children and not shared:
                relay = self._relay.get((inst.name, member))   # this reading has none: the last one
        for sess in children:
            key = (inst.name, member, str(sess.get("slot")), str(sess.get("root")))
            seen.add(key)
            cores = self._rate(key, t, float(sess.get("cpuS") or 0.0))
            if cores is not None:   # None: the first reading of this session
                if relay is not None:
                    sess["relayCores"] = round(relay, 3)
                    cores += relay
                sess["cores"] = round(cores, 3)
                self._profile(inst.level, cores, float(sess.get("rssMB") or 0.0), t)
        for key in [k for k in self._cpu_prev if k[0] == inst.name and len(k) > 1 and k[1] == member
                    and k not in seen]:
            del self._cpu_prev[key]
        return res

    def _rate(self, key: tuple[str, ...], t: float, cpu: float, tag: Any = None) -> float | None:
        """Cores since the last CPU reading under ``key``; None for the first one, a lower counter or
        another ``tag`` (number of sessions sharing the process)."""
        prev = self._cpu_prev.get(key)
        self._cpu_prev[key] = (t, cpu, tag)
        if prev is None or t <= prev[0] or cpu < prev[1] or prev[2] != tag:
            return None
        return (cpu - prev[1]) / (t - prev[0])

    def _profile(self, level: str, cores: float, mem: float, t: float, in_process: bool = False) -> None:
        """Update the learned profile of a level. E54: while the host is saturated, a process uses what
        it gets, not what it needs - the cores are then left as they are (the memory is learned): under
        eight coarse runs on eight cores the learned need fell to a third and the hub admitted more."""
        prof = self.profiles.get(level)
        saturated = self._saturated()
        if prof is None:
            start = DEFAULT_NEEDS.get(level, DEFAULT_NEED)[1] if saturated else cores
            prof = self.profiles[level] = {"coresPerSession": start, "memMBPerSession": mem, "coresPeak": start,
                                           "samples": 0}
        if not saturated:
            prof["coresPerSession"] += self.CORES_ALPHA * (cores - prof["coresPerSession"])
        values = (("memMBPerSession", mem),) if saturated else (("memMBPerSession", mem), ("coresPeak", cores))
        for name, value in values:
            peak = prof.get(name, value)
            prof[name] = value if value >= peak else peak - self.PEAK_DECAY * (peak - value)
        prof["samples"] += 1
        prof["updated"] = _iso(t)
        if in_process:
            prof["inProcess"] = True
        else:
            prof.pop("inProcess", None)

    def resources(self) -> dict[str, Any]:
        """X22: the host as the hub sees it, per level the sessions' current use and the learned profile."""
        from . import resources
        with self.cond:
            levels: dict[str, dict[str, Any]] = {}
            for inst in self.instances.values():
                lv = levels.setdefault(inst.level, {"sessions": 0, "rssMB": 0.0, "cores": 0.0})
                for sess in (inst.all_resources() or {}).get("sessions", []):
                    lv["sessions"] += 1
                    lv["rssMB"] = round(lv["rssMB"] + float(sess.get("rssMB") or 0.0), 1)
                    lv["cores"] = round(lv["cores"] + float(sess.get("cores") or 0.0), 3)
            for level, prof in self.profiles.items():
                levels.setdefault(level, {"sessions": 0, "rssMB": 0.0, "cores": 0.0})["profile"] = {
                    "coresPerSession": round(prof["coresPerSession"], 3),
                    "coresPeak": round(prof.get("coresPeak", 0.0), 3),
                    "memMBPerSession": round(prof["memMBPerSession"], 1),
                    "samples": prof["samples"], "updated": prof.get("updated"),
                    **({"inProcess": True} if prof.get("inProcess") else {})}
            busy = dict(self.host_cpu)
        host = resources.host()
        if busy:   # E54: busy and steal share since the health check before, saturated or not
            host["cpuShare"] = busy
        return {"host": host, "levels": dict(sorted(levels.items()))}

    # -- Leases ------------------------------------------------------------

    def available_levels(self) -> dict[str, float | None]:
        """Levels with a reachable instance and enabled slots; cost of the cheapest one (E27)."""
        out: dict[str, float | None] = {}
        attrs = self.registry_attributes()
        with self.cond:
            for inst in sorted(self.instances.values(), key=lambda i: i.name):
                if inst.reachable is False or inst.capacity() <= 0:
                    continue
                cost = self.effective(inst, attrs)[1]
                cur = out.get(inst.level)
                if inst.level not in out or (cost is not None and (cur is None or cost < cur)):
                    out[inst.level] = cost
        return out

    def _busy(self, name: str) -> int:
        return sum(1 for l in self.leases.values() if l.state == "granted" and l.instance == name)

    #: X21: run label of the part leases a composite takes for itself (composite.py)
    COMPOSITE_RUN = "composite:"

    def _members(self, inst: Instance) -> list[tuple[str, bool, int | None, int]]:
        """X22 (E54): the processes of an instance: (endpoint, reachable, slots or None = unlimited,
        granted leases on it). The instance's own endpoint counts as reachable until a check failed,
        a worker only after one succeeded."""
        busy: dict[str, int] = {}
        for l in self.leases.values():
            if l.state == "granted" and l.instance == inst.name:
                key = l.endpoint or inst.endpoint
                busy[key] = busy.get(key, 0) + 1
        out = [(inst.endpoint, inst.reachable is not False, inst.own_slot_limit(), busy.pop(inst.endpoint, 0))]
        for w in inst.workers:
            out.append((w.endpoint, w.reachable is True, w.slot_limit(), busy.pop(w.endpoint, 0)))
        return out

    def _free_slots(self, inst: Instance) -> int:
        """Slots of an instance a new session can get now. Without workers: capacity minus the granted
        leases (as before E54). With workers: the free slots of the processes that are reachable - a
        lease on an unreachable worker blocks only that worker - capped by the instance's own slots if
        they are set (an unlimited process then takes what the instance allows)."""
        if not inst.workers:
            return max(0, inst.capacity() - self._busy(inst.name))
        free = unlimited_free = 0
        unlimited = False
        for _endpoint, ok, limit, busy in self._members(inst):
            if not ok:
                continue
            if limit is None:   # reports 0 = unlimited: one slot like capacity(), unless the instance sets slots
                unlimited = True
                unlimited_free += 1 if busy == 0 else 0
            else:
                free += max(0, limit - busy)
        if inst.slots is not None:
            left = max(0, inst.slots - self._busy(inst.name))
            return left if unlimited else min(free, left)
        return free + unlimited_free

    def _free(self, level: str) -> int:
        """X21: free slots of a level, minus those promised to granted composites that have not taken
        their part lease yet (so that no other run takes the slot in between)."""
        free = sum(self._free_slots(i) for i in self.instances.values()
                   if i.level == level and i.reachable is not False)
        promised = sum(1 for l in self.leases.values() if l.state == "granted" and l.instance in self.instances
                       and level in self._parts(self.instances[l.instance]))
        taken = sum(1 for l in self.leases.values() if l.state == "granted" and l.level == level
                    and l.run.startswith(self.COMPOSITE_RUN))
        return free - max(0, promised - taken)

    def _parts(self, inst: Instance) -> list[str]:
        if inst.parts:
            return inst.parts
        return list((self.registry_attributes().get(inst.level) or {}).get("parts") or [])

    def _candidate(self, lease: Lease, attrs: dict[str, dict[str, Any]]) -> Instance | None:
        """The instance a level lease would get now, None if no slot is free for it."""
        level = lease.level
        own_part = lease.run.startswith(self.COMPOSITE_RUN)
        if not own_part and self._free(level) <= 0:
            return None   # the free slots are promised to composites (X21)
        candidates = [i for i in self.instances.values()
                      if i.level == level and i.reachable is not False and self._free_slots(i) > 0
                      and all(self._free(p) > 0 for p in self._parts(i))]
        if not candidates:
            return None
        # least occupied instance, then the cheapest, then by name (instances of one level have
        # the same cost when it comes from the registry, E49)
        return min(candidates, key=lambda i: (self._busy(i.name) / max(1, i.capacity()),
                                              self.effective(i, attrs)[1] or 0, i.name))

    def _member(self, inst: Instance) -> str:
        """X22 (E54): the endpoint of the instance's process a new session goes to - the least occupied
        reachable one with a free slot (an unlimited process by its number of sessions). The caller has
        checked ``_free_slots`` > 0, so there is one; without workers it is the instance's endpoint."""
        if not inst.workers:
            return inst.endpoint
        free = [(busy / (limit or 1), i, e) for i, (e, ok, limit, busy) in enumerate(self._members(inst))
                if ok and (limit is None or busy < limit)]
        if not free:   # not reached: _candidate grants only with a free slot
            LOG.warning("Instance %s: no process with a free slot - session to %s", inst.name, inst.endpoint)
            return inst.endpoint
        return min(free)[2]

    def _grant(self, lease: Lease, inst: Instance | None, now: float) -> None:
        lease.state, lease.granted, lease.blocked = "granted", now, None
        lease.instance, lease.endpoint = (inst.name, self._member(inst)) if inst is not None else (None, None)
        lease.tg, lease.wg = lease.t, now
        if lease.level != ENGINE:
            engine = self._engine_of(lease.run)
            if engine is not None:
                engine.got.add(lease.level)
            LOG.info("Lease %s: %s for run %s -> %s (%s)", lease.id, lease.level, lease.run, lease.instance,
                     lease.endpoint)
        else:
            LOG.info("Lease %s: engine for run %s", lease.id, lease.run)

    def _engines_granted(self) -> int:
        return sum(1 for l in self.leases.values() if l.level == ENGINE and l.state == "granted")

    def _engine_of(self, run: str) -> Lease | None:
        return next((l for l in self.leases.values() if l.level == ENGINE and l.run == run and l.state == "granted"),
                    None)

    def _dispatch(self) -> None:
        """Serve the queues: FIFO per level (the part leases of composites first, X21), or with
        admission by resources in the order of the response ratio (X22)."""
        if self.admission == "resources":
            return self._dispatch_resources()
        granted_any = False
        attrs = self.registry_attributes()
        now = self.clock()
        for level, queue in self.queues.items():
            while queue:
                head = self.leases[queue[0]]
                if level == ENGINE:
                    if self.engine_max and self._engines_granted() >= self.engine_max:
                        break
                    inst = None
                else:
                    inst = self._candidate(head, attrs)
                    if inst is None:
                        break
                queue.popleft()
                self._grant(head, inst, now)
                granted_any = True
        if granted_any:
            self.cond.notify_all()

    # -- X22 (E53): admission by resources -----------------------------------

    def _host(self) -> dict[str, Any]:
        """The host as the hub sees it, read at most every 2 s."""
        now = time.monotonic()
        if self._host_cache is None or now - self._host_cache[0] > 2.0:
            if self._host_reader is not None:
                value = self._host_reader()
            else:
                from . import resources
                value = resources.host()
            self._host_cache = (now, value)
        return self._host_cache[1]

    def _level_parts(self, level: str) -> list[str]:
        inst = next((i for i in self.instances.values() if i.level == level), None)
        if inst is not None:
            return self._parts(inst)
        return list((self.registry_attributes().get(level) or {}).get("parts") or [])

    def _need(self, level: str, _seen: tuple[str, ...] = ()) -> tuple[float, float]:
        """Memory (MB) and cores of one session of a level: the learned profile (E52) once it has
        MIN_SAMPLES readings, before that DEFAULT_NEEDS; a composite adds its parts."""
        prof = self.profiles.get(level)
        if prof and prof.get("samples", 0) >= MIN_SAMPLES:
            mem, cpu = float(prof["memMBPerSession"]), float(prof["coresPerSession"])
        else:
            mem, cpu = DEFAULT_NEEDS.get(level, DEFAULT_NEED)
        for part in self._level_parts(level):
            if part not in _seen and part != level:
                pm, pc = self._need(part, _seen + (level,))
                mem, cpu = mem + pm, cpu + pc
        return mem, cpu

    def _functional(self, level: str) -> bool:
        inst = next((i for i in self.instances.values() if i.level == level), None)
        resolves = self.effective(inst)[0] if inst is not None else []
        return "functional" in resolves

    def _run_need(self, lease: Lease) -> tuple[float, float]:
        """What one run holds at most: its engine, the functional simulator for the whole run if it
        uses one, and the largest of its timing levels (one at a time, E47)."""
        mem, cpu = self._need(ENGINE)
        if lease.usage and isinstance(lease.usage.get("rssMB"), (int, float)):
            mem = max(mem, float(lease.usage["rssMB"]))
        levels = lease.levels if lease.levels else sorted({i.level for i in self.instances.values()})
        timing = [self._need(l) for l in levels if not self._functional(l) and l != lease.functional]
        functional = {l for l in (lease.levels or []) if self._functional(l)}
        if lease.functional:
            functional.add(lease.functional)
        if timing:
            mem += max(m for m, _ in timing)
            cpu += max(c for _, c in timing)
        for level in sorted(functional):
            m, c = self._need(level)
            mem, cpu = mem + m, cpu + c
        return mem, cpu

    def _lease_need(self, lease: Lease) -> tuple[float, float]:
        if lease.level == ENGINE:
            return self._run_need(lease)
        if lease.run.startswith(self.COMPOSITE_RUN):
            return 0.0, 0.0          # part of a composite: counted with the composite's lease
        if self._engine_of(lease.run) is not None:
            return 0.0, 0.0          # reserved when the run was admitted
        return self._need(lease.level)

    def _budget(self) -> tuple[float, float]:
        """Memory (MB) and cores still free for new requests: what the host has available, plus what
        the granted leases use now (measured), minus what they may use at most, minus the margin."""
        host = self._host()
        granted = [l for l in self.leases.values() if l.state == "granted"]
        committed_mem = committed_cpu = 0.0
        for lease in granted:
            m, c = self._lease_need(lease)
            committed_mem, committed_cpu = committed_mem + m, committed_cpu + c
        avail = host.get("memAvailableMB")
        if not avail:
            mem = float("inf")       # no /proc/meminfo: memory is not checked
        else:
            measured = sum(float(s.get("rssMB") or 0.0) for i in self.instances.values()
                           for s in (i.all_resources() or {}).get("sessions", []) if isinstance(s, dict))
            measured += sum(float((l.usage or {}).get("rssMB") or 0.0) for l in granted if l.level == ENGINE)
            mem = float(avail) + measured - committed_mem - self.mem_margin_mb
        cores = float(host.get("cores") or 1)
        return mem, cores * self.cpu_factor - committed_cpu

    def _pace(self, level: str | None) -> float:
        if level and level in self.pace:
            return self.pace[level]
        inst = next((i for i in self.instances.values() if i.level == level), None)
        cost = self.effective(inst)[1] if inst is not None else None
        return PACE_COARSE * float(cost if isinstance(cost, (int, float)) and cost > 0 else 1.0)

    def _expected(self, lease: Lease) -> float:
        """Expected duration of a request: the simulated time it still has times the pace (learned per
        configuration for runs, per level for sessions; otherwise from the cost)."""
        if not lease.sim_end:
            return DEFAULT_EXPECTED_S
        remaining = lease.sim_end - (lease.t or 0.0)
        if remaining <= 0:
            return DEFAULT_EXPECTED_S
        if lease.level == ENGINE:
            pace = self.pace_config.get(lease.config or "")
            if pace is None:
                known = [l for l in (lease.levels or []) if not self._functional(l)]
                start = lease.start_level if lease.start_level and lease.start_level != "auto" else None
                pace = self._pace(start) if start else max((self._pace(l) for l in known), default=self._pace(None))
        else:
            pace = self._pace(lease.level)
        return max(1.0, remaining * pace)

    def _priority(self, lease: Lease, now: float) -> float:
        """Response ratio: (waiting time + expected duration) / expected duration."""
        expected = self._expected(lease)
        return (max(0.0, now - lease.requested) + expected) / expected

    @staticmethod
    def _first_levels(lease: Lease) -> list[str]:
        """The levels a run takes at its start: the functional simulator first, then its start level."""
        out = [lease.functional] if lease.functional else []
        if lease.start_level and lease.start_level != "auto":
            out.append(lease.start_level)
        return out

    def _order(self, lease: Lease, now: float) -> tuple:
        """Order of the waiting requests: a composite's own parts, then sessions of running runs, then new
        runs; within a class those waiting longer than max_wait_s first (oldest first), then by response
        ratio (highest first)."""
        cls = 0 if lease.run.startswith(self.COMPOSITE_RUN) else 2 if lease.level == ENGINE else 1
        waited = max(0.0, now - lease.requested)
        if self.max_wait_s and waited >= self.max_wait_s:
            return cls, 0, -waited, lease.requested
        return cls, 1, -self._priority(lease, now), lease.requested

    def _start_slot_free(self, lease: Lease) -> bool:
        """An engine lease is admitted only if its start level and its functional simulator have a slot
        that no admitted run is still waiting for (a start level "auto" is resolved later: unchecked)."""
        for level in self._first_levels(lease):
            if not any(i.level == level for i in self.instances.values()):
                continue             # not a level of the hub
            promised = sum(1 for l in self.leases.values() if l.level == ENGINE and l.state == "granted"
                           and level in self._first_levels(l) and level not in l.got)
            if self._free(level) - promised <= 0:
                return False
        return True

    def _dispatch_resources(self) -> None:
        now = self.clock()
        attrs = self.registry_attributes()
        mem, cpu = self._budget()
        pending = [self.leases[i] for q in self.queues.values() for i in q if i in self.leases]
        pending.sort(key=lambda l: self._order(l, now))
        # the sticky reservation: the first request in this order that did not fit holds its resources
        # until it is granted - it is next in line, and nothing that comes later takes its place
        holder = self.leases.get(self.reserved_id) if self.reserved_id else None
        if holder is None or holder.state != "queued":
            holder, self.reserved_id = None, None
        else:
            pending.remove(holder)
            pending.insert(0, holder)
        settled = now - self.started_at >= self.ttl   # after a restart the computing runs re-register first
        granted: list[Lease] = []
        for lease in pending:
            inst, lease.blocked = None, None
            need_mem, need_cpu = self._lease_need(lease)
            if lease.level == ENGINE:
                if self.engine_max and self._engines_granted() >= self.engine_max:
                    lease.blocked = "runs"
                elif not self._start_slot_free(lease):
                    lease.blocked = "slots"
            else:
                inst = self._candidate(lease, attrs)
                if inst is None:
                    lease.blocked = "slots"
            if (lease.level == ENGINE and lease.blocked in ("runs", "slots")) or (lease.level != ENGINE and inst is None):
                if lease.id == self.reserved_id:   # the holder keeps its resources while it waits for a slot
                    mem, cpu = mem - need_mem, cpu - need_cpu
                continue
            # progress: when nothing else is held (the request's own run aside), it starts even if it
            # does not fit - not right after a start of the hub, while computing runs re-register
            alone = settled and not any(l.state == "granted" and l.run != lease.run
                                        and not l.run.startswith(self.COMPOSITE_RUN) for l in self.leases.values())
            if (need_mem <= mem and need_cpu <= cpu + 1e-9) or (need_mem <= 0 and need_cpu <= 0) or alone:
                self._grant(lease, inst, now)
                granted.append(lease)
                mem, cpu = mem - need_mem, cpu - need_cpu
                if lease.id == self.reserved_id:
                    self.reserved_id = None
            else:
                lease.blocked = "memory" if need_mem > mem else "cores"
                if self.reserved_id is None:      # the first request that does not fit holds what it needs
                    self.reserved_id = lease.id
                if lease.id == self.reserved_id:
                    lease.blocked += " (reserved)"
                    mem, cpu = mem - need_mem, cpu - need_cpu
        for lease in granted:
            self.queues[lease.level].remove(lease.id)
        if granted:
            self.cond.notify_all()

    def admission_view(self) -> dict[str, Any]:
        """X22: mode, settings, what is still free, and the need per level the hub works with."""
        with self.cond:
            out: dict[str, Any] = {"mode": self.admission, "memMarginMB": self.mem_margin_mb,
                                   "cpuFactor": self.cpu_factor, "maxWaitS": self.max_wait_s,
                                   "engineMax": self.engine_max, "reserved": self.reserved_id,
                                   "engines": {"running": self._engines_granted(),
                                               "queued": len(self.queues.get(ENGINE, ()))}}
            if self.admission == "resources":
                mem, cpu = self._budget()
                out["free"] = {"memMB": None if mem == float("inf") else round(mem, 1), "cores": round(cpu, 2)}
            levels = sorted({i.level for i in self.instances.values()} | {ENGINE})
            out["needs"] = {lv: {"memMB": round(self._need(lv)[0], 1), "cores": round(self._need(lv)[1], 3),
                                 "learned": bool((self.profiles.get(lv) or {}).get("samples", 0) >= MIN_SAMPLES),
                                 "paceSPerSimS": round(self.pace.get(lv, self._pace(lv)), 5)}
                            for lv in levels}
            if self.pace_config:
                out["paceByConfig"] = {k: round(v, 5) for k, v in sorted(self.pace_config.items())}
            return out

    def acquire(self, level: str, run: str, progress: dict[str, Any] | None = None) -> Lease:
        if not NAME_RE.match(level):
            raise HubError(400, "Invalid level")
        if not run:
            raise HubError(400, "run is missing")
        with self.cond:
            if level != ENGINE and not any(i.level == level for i in self.instances.values()):
                raise HubError(404, f"No simulator registered for level {level}")
            if level == ENGINE:      # X22: a repeated request (e.g. after a timeout) gets the same lease
                existing = next((l for l in self.leases.values() if l.level == ENGINE and l.run == run
                                 and l.state in ("queued", "granted")), None)
                if existing is not None:
                    existing.last_seen = self.clock()
                    return existing
            request = (progress or {}).get("request")
            request = request[:64] if isinstance(request, str) and request else None
            if request is not None:  # E58: the client repeats a request whose answer it did not get
                existing = next((l for l in self.leases.values() if l.request == request and l.run == run
                                 and l.level == level and l.state in ("queued", "granted")), None)
                if existing is not None:
                    existing.last_seen = self.clock()
                    LOG.info("Lease %s: repeated request %s for run %s", existing.id, request, run)
                    return existing
            now = self.clock()
            lease = Lease(id=uuid.uuid4().hex[:16], level=level, run=run, requested=now, last_seen=now,
                          request=request)
            if progress:
                self._apply_progress(lease, progress)
                if level == ENGINE:
                    self._apply_engine_fields(lease, progress)
            self.leases[lease.id] = lease
            if level == ENGINE and progress and progress.get("running") is True:
                # X22: a run that already computes (the hub restarted or its lease expired) is
                # registered again at once, so that its memory counts
                self._grant(lease, None, now)
                LOG.info("Lease %s: engine of run %s registered again (already running)", lease.id, run)
                return lease
            queue = self.queues.setdefault(level, deque())
            if run.startswith(self.COMPOSITE_RUN):
                queue.appendleft(lease.id)   # X21: a composite already holds its own slot - its parts first
            else:
                queue.append(lease.id)
            LOG.info("Lease %s requested: %s for run %s", lease.id, level, run)
            self._dispatch()
            return lease

    def wait(self, lease_id: str, timeout: float) -> Lease:
        deadline = self.clock() + max(0.0, timeout)
        with self.cond:
            lease = self._lease(lease_id)
            lease.last_seen = self.clock()
            while lease.state == "queued":
                remaining = deadline - self.clock()
                if remaining <= 0:
                    break
                self.cond.wait(timeout=min(remaining, 1.0))
                lease.last_seen = self.clock()
            return lease

    def touch(self, lease_id: str) -> Lease:
        """Query without waiting; counts as a heartbeat."""
        with self.cond:
            lease = self._lease(lease_id)
            if lease.state in ("queued", "granted"):
                lease.last_seen = self.clock()
            return lease

    def heartbeat(self, lease_id: str, progress: dict[str, Any]) -> Lease:
        with self.cond:
            lease = self._lease(lease_id)
            if lease.state not in ("queued", "granted"):
                raise HubError(410, f"Lease {lease_id} is {lease.state}")
            now = self.clock()
            lease.last_seen = now
            self._apply_progress(lease, progress)
            if lease.state == "granted" and lease.tg is None and lease.t is not None:
                lease.tg, lease.wg = lease.t, now        # X22: the pace is measured from here
            usage = progress.get("usage")
            if lease.level == ENGINE and isinstance(usage, dict):   # X22: the engine process of the run
                lease.usage = {k: usage[k] for k in ("cpuS", "rssMB") if isinstance(usage.get(k), (int, float))}
                if "cpuS" in lease.usage and lease.state == "granted":
                    cores = self._rate((ENGINE, lease.run), now, float(lease.usage["cpuS"]))
                    if cores is not None:
                        self._profile(ENGINE, cores, float(lease.usage.get("rssMB") or 0.0), now)
            return lease

    def _apply_engine_fields(self, lease: Lease, p: dict[str, Any]) -> None:
        """X22: what the orchestrator states about a run: configuration, levels, start level, run limit."""
        if isinstance(p.get("config"), str):
            lease.config = p["config"]
        levels = p.get("levels")
        if isinstance(levels, list) and levels and all(isinstance(l, str) and NAME_RE.match(l) for l in levels):
            lease.levels = sorted(set(levels))
        if isinstance(p.get("startLevel"), str) and p["startLevel"]:
            lease.start_level = p["startLevel"]
        if isinstance(p.get("functional"), str) and NAME_RE.match(p["functional"]):
            lease.functional = p["functional"]
        if isinstance(p.get("max"), int) and not isinstance(p.get("max"), bool) and p["max"] >= 0:
            self.engine_max = p["max"]

    @staticmethod
    def _apply_progress(lease: Lease, p: dict[str, Any]) -> None:
        if isinstance(p.get("t"), (int, float)):
            lease.t = float(p["t"])
        if isinstance(p.get("simEnd"), (int, float)):
            lease.sim_end = float(p["simEnd"])
        started = _parse_iso(p.get("runStarted"))
        if started is not None:
            lease.run_started = started

    def release(self, lease_id: str, state: str = "released") -> Lease:
        with self.cond:
            lease = self._lease(lease_id)
            if lease.state == "queued":
                self.queues.get(lease.level, deque()).remove(lease.id)
                lease.state = "cancelled"
            elif lease.state == "granted":
                lease.state = state
                if state == "released":
                    self._learn_pace(lease, self.clock())
            else:
                return lease
            lease.ended = self.clock()
            if lease.level == ENGINE:
                self._cpu_prev.pop((ENGINE, lease.run), None)
            elif lease.instance in self.instances and lease.state != "cancelled":
                # X22: the ended session is still in the last report while the host already has its
                # memory back - forget the report of its process until the next health check (conservative)
                inst = self.instances[lease.instance]
                worker = next((w for w in inst.workers if w.endpoint == lease.endpoint), None)
                if worker is not None:
                    worker.resources = None
                else:
                    inst.resources = None
            if self.reserved_id == lease.id:
                self.reserved_id = None
            del self.leases[lease.id]
            self.recent.appendleft(lease)
            LOG.info("Lease %s %s (%s, run %s)", lease.id, lease.state, lease.level, lease.run)
            self._dispatch()
            self.cond.notify_all()
            return lease

    #: weight of a new measurement of the pace
    PACE_ALPHA = 0.3

    def _learn_pace(self, lease: Lease, now: float) -> None:
        """X22: wall seconds per simulated second while the lease was held (per level; per
        configuration for an engine lease)."""
        if lease.tg is None or lease.wg is None or lease.t is None or lease.t - lease.tg <= 1.0:
            return
        sample = (now - lease.wg) / (lease.t - lease.tg)
        table, key = (self.pace_config, lease.config) if lease.level == ENGINE else (self.pace, lease.level)
        if not key or sample <= 0:
            return
        old = table.get(key)
        table[key] = sample if old is None else old + self.PACE_ALPHA * (sample - old)

    def expire(self) -> list[str]:
        """Expire leases without a heartbeat for ttl seconds."""
        with self.cond:
            now = self.clock()
            stale = [l.id for l in self.leases.values() if now - l.last_seen > self.ttl]
        for lid in stale:
            try:
                self.release(lid, state="expired")
                LOG.warning("Lease %s expired (no heartbeat for %.0f s)", lid, self.ttl)
            except HubError:
                pass
        return stale

    def _lease(self, lease_id: str) -> Lease:
        lease = self.leases.get(lease_id)
        if lease is None:
            old = next((l for l in self.recent if l.id == lease_id), None)
            if old is not None:
                return old
            raise HubError(404, f"Unknown lease {lease_id}")
        return lease

    # -- Views -------------------------------------------------------------

    def _instance_view(self, inst: Instance, attrs: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        out = inst.config()
        resolves, cost, source = self.effective(inst, attrs)
        out.pop("resolves", None)
        out.pop("cost", None)
        if resolves:
            out["resolves"] = resolves
        if cost is not None:
            out["cost"] = cost
        out["attributesFrom"] = source           # E49: "registry" or "instance"
        out.update({"capacity": inst.capacity(), "busy": self._busy(inst.name), "reachable": inst.reachable,
                    "checked": _iso(inst.checked)})
        if inst.sessions is not None:
            out["sessions"] = inst.sessions + sum(w.sessions or 0 for w in inst.workers)
        if inst.info:
            out["info"] = inst.info
        if inst.workers:   # X22 (E54): the further processes of the sim host
            busy: dict[str, int] = {}
            for l in self.leases.values():
                if l.state == "granted" and l.instance == inst.name and l.endpoint:
                    busy[l.endpoint] = busy.get(l.endpoint, 0) + 1
            out["workers"] = [{**w.view(), "busy": busy.get(w.endpoint, 0)} for w in inst.workers]
        res = inst.all_resources()
        if res:   # X22
            out["resources"] = {"sessions": res.get("sessions", []), "simhost": res.get("simhost", {})}
        return out

    def simulators(self) -> list[dict[str, Any]]:
        attrs = self.registry_attributes()
        with self.cond:
            return [self._instance_view(i, attrs) for i in self.instances.values()]

    def _queued_extra(self, lease: Lease, now: float, out: dict[str, Any]) -> dict[str, Any]:
        if lease.state == "queued" and self.admission == "resources":   # X22
            out["expectedS"] = round(self._expected(lease), 1)
            out["priority"] = round(self._priority(lease, now), 3)
        return out

    def lease_view(self, lease: Lease) -> dict[str, Any]:
        with self.cond:
            position = None
            if lease.state == "queued":
                q = self.queues.get(lease.level, deque())
                position = list(q).index(lease.id) + 1 if lease.id in q else None
            now = self.clock()
            return self._queued_extra(lease, now, lease.view(now, position))

    def status(self) -> dict[str, Any]:
        attrs = self.registry_attributes()
        with self.cond:
            now = self.clock()
            levels: dict[str, dict[str, Any]] = {}
            for inst in self.instances.values():
                lv = levels.setdefault(inst.level, {"level": inst.level, "slots": 0, "busy": 0, "queued": 0,
                                                    "instances": 0, "reachable": 0})
                lv["slots"] += inst.capacity()
                lv["busy"] += self._busy(inst.name)
                lv["instances"] += 1
                lv["reachable"] += 1 if inst.reachable else 0
            for level, q in self.queues.items():
                if level in levels:
                    levels[level]["queued"] = len(q)
            leases = []
            for lease in sorted(self.leases.values(), key=lambda l: l.requested):
                position = None
                if lease.state == "queued":
                    q = list(self.queues.get(lease.level, deque()))
                    position = q.index(lease.id) + 1 if lease.id in q else None
                leases.append(self._queued_extra(lease, now, lease.view(now, position)))
            return {
                "time": _iso(now),
                "levels": list(levels.values()),
                "instances": [self._instance_view(i, attrs) for i in self.instances.values()],
                "leases": leases,
                "recent": [l.view(now) for l in list(self.recent)[:20]],
            } | {"resources": self.resources(), "admission": self.admission_view()}


def _int_or_none(v: Any) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


# -- HTTP ------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    hub: Hub
    server_version = f"mlps-hub/{VERSION}"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet; the hub logs leases itself
        LOG.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, body: Any | None) -> None:
        data = b"" if body is None else (json.dumps(body, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _body(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        if n == 0:
            return {}
        try:
            doc = json.loads(self.rfile.read(n).decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError) as e:
            raise HubError(400, f"Invalid JSON: {e}") from e
        if not isinstance(doc, dict):
            raise HubError(400, "JSON object expected")
        return doc

    def _route(self, method: str) -> None:
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        if parts[:2] != ["api", "v1"]:
            raise HubError(404, "Only /api/v1/...")
        p = parts[2:]
        q = parse_qs(url.query)
        hub = self.hub
        if p == ["info"] and method == "GET":
            return self._send(200, {"name": "mlps-hub", "version": VERSION, "api": "v1", "ttlS": hub.ttl})
        if p == ["simulators"] and method == "GET":
            return self._send(200, {"simulators": hub.simulators()})
        if len(p) == 2 and p[0] == "simulators":
            if method == "PUT":
                return self._send(200, hub.put_instance(p[1], self._body()))
            if method == "DELETE":
                hub.delete_instance(p[1])
                return self._send(204, None)
        if p == ["status"] and method == "GET":
            return self._send(200, hub.status())
        if p == ["leases"] and method == "POST":
            body = self._body()
            lease = hub.acquire(str(body.get("level") or ""), str(body.get("run") or ""), body)
            wait = float(body.get("wait") or 0)
            if wait > 0 and lease.state == "queued":
                lease = hub.wait(lease.id, min(wait, 300.0))
            return self._send(200 if lease.state == "granted" else 202, hub.lease_view(lease))
        if len(p) == 2 and p[0] == "leases":
            if method == "GET":
                wait = float(q.get("wait", ["0"])[0] or 0)
                lease = hub.wait(p[1], min(wait, 300.0)) if wait > 0 else hub.touch(p[1])
                return self._send(200, hub.lease_view(lease))
            if method == "PUT":
                return self._send(200, hub.lease_view(hub.heartbeat(p[1], self._body())))
            if method == "DELETE":
                return self._send(200, hub.lease_view(hub.release(p[1])))
        raise HubError(404, f"{method} {url.path}")

    def _handle(self, method: str) -> None:
        try:
            self._route(method)
        except HubError as e:
            self._send(e.status, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            LOG.exception("Error in %s %s", method, self.path)
            self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")


class HubHTTPServer(ThreadingHTTPServer):
    #: E58: accept queue; the default of 5 overflows when a dozen switching runs and the health checks
    #: connect at once while the host is busy (runs failed with "header parser received no bytes")
    request_queue_size = 128


def serve(hub: Hub, bind: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"hub": hub})
    server = HubHTTPServer((bind, port), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="hub-http", daemon=True).start()
    return server


def start_background(hub: Hub, health_interval: float, stop: threading.Event) -> None:
    def loop() -> None:
        while not stop.is_set():
            try:
                hub.check_health()
                hub.expire()
            except Exception:  # noqa: BLE001
                LOG.exception("Background check")
            stop.wait(health_interval)
    threading.Thread(target=loop, name="hub-health", daemon=True).start()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="mlps-hub", description=__doc__.splitlines()[0])
    ap.add_argument("--data", type=Path, help="directory for registry.json (without: in memory only)")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--ttl", type=float, default=60.0, help="seconds without a heartbeat until a lease expires")
    ap.add_argument("--health-interval", type=float, default=5.0)
    import os
    ap.add_argument("--admission", choices=ADMISSION_MODES, default=os.environ.get("MLPS_ADMISSION") or "slots",
                    help="X22: slots (FIFO per level) or resources (memory and cores, response ratio); "
                         "default MLPS_ADMISSION or slots")
    ap.add_argument("--mem-margin-mb", type=float,
                    default=float(os.environ.get("MLPS_ADMISSION_MEM_MARGIN_MB") or 1024),
                    help="X22: memory the admission keeps free (MB)")
    ap.add_argument("--cpu-factor", type=float, default=float(os.environ.get("MLPS_ADMISSION_CPU_FACTOR") or 1.0),
                    help="X22: cores the admission may hand out, as a multiple of the host's cores")
    ap.add_argument("--max-wait-s", type=float, default=float(os.environ.get("MLPS_ADMISSION_MAX_WAIT_S") or 1800),
                    help="X22: a request waiting longer goes first, whatever its response ratio (0 = none)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    hub = Hub(args.data / "registry.json" if args.data else None, ttl=args.ttl,
              admission=args.admission, mem_margin_mb=args.mem_margin_mb, cpu_factor=args.cpu_factor,
              max_wait_s=args.max_wait_s, saturation=True)
    hub.check_health()
    stop = threading.Event()
    start_background(hub, args.health_interval, stop)
    server = serve(hub, args.bind, args.port)
    LOG.info("mlps-hub %s listening on %s:%d, %d instances, TTL %.0f s, admission %s", VERSION, args.bind,
             args.port, len(hub.instances), args.ttl, args.admission)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.shutdown()
