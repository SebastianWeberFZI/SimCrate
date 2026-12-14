"""gRPC server: one simulator as a service (MLPS Simulator API v1 and FMI 3 API, E17).

Usage:
    python -m mlps_simhost --config sims/coarse/simhost.yaml
    python -m mlps_simhost --driver reference --port 50051

Configuration (YAML, all fields optional except driver):
    name: MlpsQueueingRs
    suggested_level: coarse
    port: 50051
    profile: 2
    driver: fmi3            # fmi3 | lineproto | reference | composite (X21)
    fmi3:
      library: /opt/mlps/MlpsQueueingRs.so
      model_identifier: MlpsQueueingRs
      instantiation_token: "{4d4c5053-...}"
      resource_path: ""
    lineproto:
      command: [java, -cp, /opt/mlps/classes, de.fzi....SlingshotRsFmuMain]
      cwd: /opt/mlps
      slot_port: {base: 3579, step: 16}   # optional: {slot}/{slot_port} in the command
    environment: {MLPS_ALLOCATION: /models/...}   # defaults per session
    properties: {fidelity: coarse, resolves: throughput}
    slots: 2                # concurrent sessions (0 = unlimited); environment MLPS_SLOTS takes precedence
    workers: 1              # X22 (E54): sim host processes; environment MLPS_WORKERS takes precedence
    worker_port_step: 100   # worker i listens on port + i * step (worker 0 on port)
    composite:              # only with driver composite (X21, E51): primary + observers, see drivers/composite.py
      hub: http://127.0.0.1:8090/api/v1/
      primary: {level: renode}
      observers: [{level: dramsys, prefix: dramsys}]

Describe additionally reports ``slots`` and ``sessions`` (open sessions) in
properties - the simulator hub reads capacity and occupancy from them.

Workers (X22, E54): one Python process computes on at most about one core (one
interpreter), so the sessions of a level slow each other down once their relaying
needs more than that (four coarse sessions in one process: 2.2 times the wall clock
each). With ``workers: N`` the sim host started first (worker 0, on ``port``) starts
N-1 more processes of itself on ``port + i * worker_port_step`` and divides the slots
among them (each worker numbers its slots on from where the one before stopped, so
slot ports stay distinct). Worker 0 reports the other workers' ports in Describe
(``mlps.workers``); the hub hands the sessions of the level out over all of them. A
worker that ends is started again; the workers end with worker 0.
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import signal
import sys
import threading
import time
import uuid
from concurrent import futures
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import grpc

from mlps.simulator.v1 import simulator_pb2 as pb
from mlps.simulator.v1 import simulator_pb2_grpc as pb_grpc

from .drivers.base import Driver, DriverError, ObservableSpec
from .profile import ProfileSession, StepOutcome

LOG = logging.getLogger("mlps_simhost")
API_VERSION = "mlps.simulator.v1"


@dataclass
class HostConfig:
    name: str = "simulator"
    suggested_level: str = ""
    port: int = 50051
    profile: int = 2
    driver: str = "reference"
    fmi3: dict[str, Any] = field(default_factory=dict)
    lineproto: dict[str, Any] = field(default_factory=dict)
    environment: dict[str, str] = field(default_factory=dict)
    properties: dict[str, str] = field(default_factory=dict)
    slots: int = 0
    #: E26: known observables for Describe/GetModelDescription without an instance
    #: (list of {name, unit, kind, description}); otherwise the service learns them
    #: from the first instance that is asked for them.
    observables: list[dict[str, Any]] = field(default_factory=list)
    #: X21 (E51): composite simulator (hub, primary, observers) - see drivers/composite.py
    composite: dict[str, Any] = field(default_factory=dict)
    #: X22 (E54): number of sim host processes and the port distance between them
    workers: int = 1
    worker_port_step: int = 100

    @staticmethod
    def load(path: Path) -> "HostConfig":
        import yaml
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return HostConfig(**data)

    def driver_factory(self) -> Callable[[int], Driver]:
        """Driver per session; the argument is the slot (0, 1, ...) of the session."""
        if self.driver == "reference":
            from .drivers.reference import ReferenceQueueingDriver
            return lambda slot: ReferenceQueueingDriver()
        if self.driver == "fmi3":
            from .drivers.fmi3_ctypes import Fmi3CtypesDriver
            f = self.fmi3
            return lambda slot: Fmi3CtypesDriver(Path(f["library"]), f["model_identifier"],
                                                 f["instantiation_token"], f.get("resource_path", ""),
                                                 f.get("model_description"))
        if self.driver == "composite":
            from .drivers.composite import CompositeDriver
            cfg = self.composite
            label = f"composite:{self.suggested_level or self.name}"
            return lambda slot: CompositeDriver(cfg, run_label=f"{label}/{slot}")
        if self.driver == "lineproto":
            from .drivers.lineproto import LineProtocolDriver
            lp = self.lineproto
            return lambda slot: LineProtocolDriver(slot_command(lp, slot), lp.get("cwd"),
                                                   float(lp.get("startup_timeout_s", 120)))
        raise ValueError(f"Unknown driver '{self.driver}'")


@dataclass(frozen=True)
class WorkerLayout:
    """X22 (E54): which worker this process is, where it listens and which slots it has."""
    count: int = 1
    index: int = 0
    port: int = 50051
    slots: int = 0          # this worker's slots (0 = unlimited)
    slot_offset: int = 0    # its first slot number
    ports: tuple[int, ...] = ()   # the ports of all workers, worker 0 first


#: X22: slot numbers of a worker when the slots are unlimited (0): far enough apart for the slot ports
UNLIMITED_SLOT_SPAN = 100


def worker_layout(config: HostConfig, env: dict[str, str] | None = None) -> WorkerLayout:
    """Number of workers (MLPS_WORKERS, otherwise ``workers``), this process's index
    (MLPS_WORKER_INDEX, set by worker 0 for the others) and its share of the slots
    (MLPS_SLOTS, otherwise ``slots``): the first ``slots % count`` workers get one more."""
    env = os.environ if env is None else env
    raw_count = str(env.get("MLPS_WORKERS", "")).strip()
    count = int(raw_count) if raw_count else int(config.workers or 1)
    raw_slots = str(env.get("MLPS_SLOTS", "")).strip()
    slots = int(raw_slots) if raw_slots else int(config.slots or 0)
    if count < 1:
        raise ValueError(f"workers must be at least 1, not {count}")
    if slots > 0:
        count = min(count, slots)   # a worker without a slot would only take memory
    index = int(str(env.get("MLPS_WORKER_INDEX", "0")).strip() or 0)
    if not 0 <= index < count:
        raise ValueError(f"MLPS_WORKER_INDEX {index} outside 0..{count - 1}")
    step = int(config.worker_port_step or 100)
    ports = tuple(int(config.port) + i * step for i in range(count))
    if count > 1 and (step < 1 or ports[-1] > 65535):
        raise ValueError(f"worker ports {ports[0]} + i * {step} outside 1..65535 for {count} workers")
    if slots > 0:
        shares = [slots // count + (1 if i < slots % count else 0) for i in range(count)]
        own, offset = shares[index], sum(shares[:index])
    else:
        own, offset = 0, index * UNLIMITED_SLOT_SPAN
    return WorkerLayout(count=count, index=index, port=ports[index], slots=own, slot_offset=offset, ports=ports)


def slot_command(lp: dict[str, Any], slot: int) -> list[str]:
    """Command of a child process for one slot.

    ``{slot}`` becomes the slot number, ``{slot_port}`` becomes ``base + slot * step``
    from ``lineproto.slot_port``. This gives parallel children separate ports
    (Renode monitor) without changing the Java child.
    """
    sp = lp.get("slot_port") or {}
    port = int(sp.get("base", 0)) + slot * int(sp.get("step", 16))
    return [str(a).replace("{slot}", str(slot)).replace("{slot_port}", str(port)) for a in lp["command"]]


def _outcome(o: StepOutcome) -> pb.StepResponse:
    obs = o.observables
    return pb.StepResponse(
        completions=[pb.Completion(job_id=c.job_id, time=c.time, queue_length=c.queue_length)
                     for c in o.completions],
        submitted=[pb.Submitted(job_id=s.job_id, queue_length=s.queue_length) for s in o.submitted],
        clock=o.clock,
        next_event_time=o.next_event_time,
        observables=pb.Observables(queue_length=obs.queue_length, busy=obs.busy,
                                   next_completion=obs.next_completion) if obs else None,
    )


class SimulatorService(pb_grpc.ResourceSimulatorServicer):
    def __init__(self, config: HostConfig, layout: WorkerLayout | None = None) -> None:
        self.config = config
        if layout is None:
            env_slots = os.environ.get("MLPS_SLOTS", "").strip()
            layout = WorkerLayout(port=int(config.port),
                                  slots=int(env_slots) if env_slots else int(config.slots or 0))
        self.layout = layout
        self.slots = layout.slots
        self._new_driver = config.driver_factory()
        self._sessions: dict[str, tuple[ProfileSession, threading.Lock]] = {}
        self._slot_of: dict[str, int] = {}     # session -> slot
        self._lock = threading.Lock()
        self._opening = 0                # sessions being opened (count towards slots)
        self._specs: list[ObservableSpec] = [ObservableSpec.from_dict(d) for d in config.observables]
        if not self._specs and config.driver in ("fmi3", "reference"):
            # known statically: modelDescription.xml or the reference driver
            try:
                self._specs = self._new_driver(0).observable_specs()
            except Exception:  # noqa: BLE001 - information only; the first instance shows the error
                self._specs = []

    # -- E26: observables --------------------------------------------------

    def known_specs(self) -> list[ObservableSpec]:
        with self._lock:
            return list(self._specs)

    def remember_specs(self, specs: list[ObservableSpec]) -> None:
        with self._lock:
            if not self._specs:
                self._specs = list(specs)

    # -- Helpers -----------------------------------------------------------

    #: X22: a resource report is reused for this long (the hub asks every 5 s; /proc is read once)
    RESOURCES_TTL_S = 2.0

    def resources(self) -> dict:
        """X22: resource use per open session (the child processes with their descendants), of the sim
        host itself (in-process drivers count there) and of the host as this container sees it."""
        from . import resources
        with self._lock:
            entries = [(self._slot_of.get(sid), entry[0]) for sid, entry in self._sessions.items()]
        parents = None
        sessions = []
        offset = self.layout.slot_offset
        entries = [(None if slot is None else offset + slot, obj) for slot, obj in entries]
        for slot, obj in sorted(entries, key=lambda e: (e[0] is None, e[0] or 0)):
            # a resource session or FMI instance holds a driver
            source = getattr(obj, "driver", obj)
            pids = source.process_ids() if hasattr(source, "process_ids") else None
            if pids is None:
                sessions.append({"slot": slot, "inProcess": True})
                continue
            if parents is None:
                parents = resources._parents()
            sessions.append({"slot": slot, **resources.usage(pids, parents)})
        return {"sessions": sessions, "simhost": resources.own_usage(), "host": resources.host()}

    def _resources_json(self) -> str:
        import json
        now = time.monotonic()
        cached = getattr(self, "_resources_cache", None)
        if cached is None or now - cached[0] > self.RESOURCES_TTL_S:
            cached = (now, json.dumps(self.resources(), separators=(",", ":")))
            self._resources_cache = cached
        return cached[1]

    def info(self, with_resources: bool = True) -> pb.SimulatorInfo:
        props = {str(k): str(v) for k, v in self.config.properties.items()}
        with self._lock:
            props["sessions"] = str(len(self._sessions))
        props["slots"] = str(self.slots)
        if self.layout.count > 1:   # X22 (E54): worker 0 names the others, every worker says which it is
            props["mlps.worker"] = f"{self.layout.index}/{self.layout.count}"
            if self.layout.index == 0:
                props["mlps.workers"] = ",".join(str(p) for p in self.layout.ports[1:])
        if with_resources:
            try:   # X22: read by the hub with every health check (Describe only, not in Open)
                props["mlps.resources"] = self._resources_json()
            except Exception as e:  # noqa: BLE001 - information only
                LOG.debug("Resources not readable: %s", e)
        return pb.SimulatorInfo(
            name=self.config.name, suggested_level=self.config.suggested_level,
            api_version=API_VERSION, mlps_profile=self.config.profile,
            observables=["queueLength", "busy", "nextCompletion"] + [s.name for s in self.known_specs()],
            state_formats=["MLPSRS1"],
            driver=self.config.driver, properties=props)

    def _session(self, sid: str, context) -> tuple[ProfileSession, threading.Lock]:
        with self._lock:
            entry = self._sessions.get(sid)
        if entry is None:
            context.abort(grpc.StatusCode.NOT_FOUND, f"Unknown session {sid}")
        return entry

    @staticmethod
    def _guard(context, fn):
        try:
            return fn()
        except ValueError as e:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))
        except DriverError as e:
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(e))

    # -- RPCs --------------------------------------------------------------

    def Describe(self, request, context):
        return self.info()

    # -- Slots (shared by sessions of API v1 and FMI instances, E17) --

    def reserve(self) -> tuple[str, int] | None:
        """Reserve a slot: (id, slot), or None if all are busy."""
        with self._lock:
            if self.slots > 0 and len(self._sessions) + self._opening >= self.slots:
                return None
            self._opening += 1
            taken = set(self._slot_of.values())
            slot = next(i for i in range(len(taken) + 1) if i not in taken)
            sid = uuid.uuid4().hex
            self._slot_of[sid] = slot
            return sid, slot

    def commit(self, sid: str, obj: Any) -> threading.Lock:
        """Complete the reservation; ``obj`` needs close()."""
        lock = threading.Lock()
        with self._lock:
            self._sessions[sid] = (obj, lock)
            self._opening -= 1
        return lock

    def abort(self, sid: str) -> None:
        with self._lock:
            self._slot_of.pop(sid, None)
            self._opening -= 1

    def environment(self, extra: Any) -> dict[str, str]:
        env = dict(self.config.environment)
        env.update(extra)
        return env

    def new_driver(self, slot: int) -> Driver:
        """Driver for a local slot of this worker; the driver gets the slot number of the container
        (X22: the workers number their slots on from each other, so slot ports stay distinct)."""
        return self._new_driver(self.layout.slot_offset + slot)

    def full_message(self) -> str:
        return f"All {self.slots} slots busy (allocation via the simulator hub)"

    def release(self, sid: str) -> Any:
        """Remove the session or instance and free its slot; returns it (or None)."""
        with self._lock:
            entry = self._sessions.pop(sid, None)
            self._slot_of.pop(sid, None)
        self._resources_cache = None   # X22: the next report no longer lists the session
        return entry

    def Open(self, request, context):
        reserved = self.reserve()
        if reserved is None:
            context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, self.full_message())
        sid, slot = reserved
        env = self.environment(request.options)
        rate = request.processing_rate if request.processing_rate > 0 else 1.0
        session = None
        try:
            session = ProfileSession(self.new_driver(slot), self.config.profile)
            initial = self._guard(context, lambda: session.open(rate, env, request.start_time))
        except BaseException:
            if session is not None:   # X21: free what the driver holds (child process, a composite's part leases)
                try:
                    session.driver.close()
                except Exception:  # noqa: BLE001 - the first error is the one to report
                    pass
            self.abort(sid)
            raise
        self.commit(sid, session)
        LOG.info("Session %s open (slot %d, rate=%r, options=%s)", sid, self.layout.slot_offset + slot, rate,
                 sorted(env))
        return pb.OpenResponse(session_id=sid, info=self.info(with_resources=False), initial=_outcome(initial))

    def Step(self, request, context):
        session, lock = self._session(request.session_id, context)
        jobs = [(j.id, j.demand) for j in request.submit]
        with lock:
            return _outcome(self._guard(context, lambda: session.step(request.advance_to, jobs)))

    def Observe(self, request, context):
        session, lock = self._session(request.session_id, context)
        with lock:
            o = self._guard(context, session.observe)
            values = self._guard(context, session.driver.observables)
        return pb.Observables(queue_length=o.queue_length, busy=o.busy, next_completion=o.next_completion,
                              values=values)

    def GetState(self, request, context):
        session, lock = self._session(request.session_id, context)
        with lock:
            text = self._guard(context, session.get_state)
        return pb.State(format="MLPSRS1", text=text)

    def SetState(self, request, context):
        session, lock = self._session(request.session_id, context)
        with lock:
            return _outcome(self._guard(context, lambda: session.set_state(request.state.text)))

    def Close(self, request, context):
        entry = self.release(request.session_id)
        if entry is not None:
            session, lock = entry
            with lock:
                session.close()
            LOG.info("Session %s closed", request.session_id)
        return pb.CloseResponse()

    def close_all(self) -> None:
        with self._lock:
            entries = list(self._sessions.values())
            self._sessions.clear()
            self._slot_of.clear()
        for session, lock in entries:
            with lock:
                try:
                    session.close()
                except DriverError:
                    pass


def serve(config: HostConfig, address: str | None = None, max_workers: int = 8,
          layout: WorkerLayout | None = None) -> tuple[grpc.Server, SimulatorService, int]:
    from .fmi3_service import Fmi3Service, add_to_server

    service = SimulatorService(config, layout)
    # One thread per open FMI stream (Session), plus the unary calls
    # E54: without SO_REUSEPORT (gRPC's default) a port taken by another service makes the start fail
    # instead of sharing its connections at random - all services share one network namespace
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=max(max_workers, 2 * (service.slots or 4) + 4)),
                         options=[("grpc.so_reuseport", 0)])
    pb_grpc.add_ResourceSimulatorServicer_to_server(service, server)
    add_to_server(Fmi3Service(service), server)
    port = server.add_insecure_port(address or f"[::]:{service.layout.port}")
    server.start()
    return server, service, port


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="mlps-simhost", description=__doc__.splitlines()[0])
    ap.add_argument("--config", type=Path)
    ap.add_argument("--driver", choices=["reference", "fmi3", "lineproto", "composite"])
    ap.add_argument("--port", type=int)
    ap.add_argument("--bind", default="[::]", help="address (default [::]; local only: 127.0.0.1)")
    ap.add_argument("--probe", metavar="HOST:PORT", help="instead of serving: check a running service (smoke test)")
    ap.add_argument("--level", default="", help="with --probe: expected level")
    args = ap.parse_args(argv)
    if args.probe:
        from .probe import probe

        raise SystemExit(probe(args.probe, args.level))
    config = HostConfig.load(args.config) if args.config else HostConfig()
    if args.driver:
        config.driver = args.driver
    if args.port:
        config.port = args.port
    layout = worker_layout(config)
    tag = f" w{layout.index}" if layout.count > 1 else ""
    logging.basicConfig(level=logging.INFO, format=f"%(asctime)s %(levelname)s %(name)s{tag} %(message)s")
    workers = None
    if layout.index > 0:
        from .workers import die_with_parent
        die_with_parent()
    if layout.count > 1 and layout.index == 0:
        from .workers import Workers
        workers = Workers(layout.count, list(argv) if argv is not None else sys.argv[1:])
        workers.start()
    server, service, port = serve(config, f"{args.bind}:{layout.port}", layout=layout)
    LOG.info("%s (%s, driver %s) listening on %s:%d%s", config.name, API_VERSION, config.driver, args.bind, port,
             f" (worker {layout.index} of {layout.count}, {layout.slots or 'unlimited'} slots from "
             f"{layout.slot_offset})" if layout.count > 1 else "")
    # E64: the handler only appends. It used to set a threading.Event the main thread was waiting on;
    # a signal that arrived while the main thread held the Event's lock inside wait() ran the handler on
    # top of it, and set() waited for that lock forever: the process never ended (a worker outlived
    # worker 0, podman stop needed its kill timeout).
    stopping: list[int] = []

    def terminate(signum, frame):  # noqa: ARG001 - podman stop sends SIGTERM: close sessions and workers
        stopping.append(signum)

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, terminate)
    parent = os.environ.get("MLPS_WORKER_PARENT", "") if layout.index > 0 else ""
    try:
        while not stopping:
            time.sleep(1.0)
            if stopping:
                break
            if workers is not None:
                workers.check()   # from the main thread: the parent-death signal belongs to it
            elif parent.isdigit() and os.getppid() != int(parent):
                # the parent-death signal is the fast way out; this catches one that did not come
                LOG.warning("Worker 0 (pid %s) has ended - this worker ends too", parent)
                break
    except KeyboardInterrupt:
        pass
    finally:
        if stopping:
            LOG.info("SIGTERM - closing sessions%s", " and workers" if workers is not None else "")
        stopped = server.stop(grace=2)   # no new sessions from here on
        if workers is not None:
            workers.terminate()          # they close their sessions meanwhile
        service.close_all()
        if workers is not None:
            workers.wait()
        stopped.wait(2)
