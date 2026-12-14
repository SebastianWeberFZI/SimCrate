"""Composite simulator (X21, E51): primary + observers behind one interface.

- the primary's results are byte-identical to the primary alone (passive coupling),
- every observer receives the same jobs and reports its observables under its prefix,
- state transfer goes to the primary, the observers follow its time,
- with the hub: the parts' slots are leased and released again,
- a composite service is an ordinary Sim-Host (Simulator API v1 and FMI 3 API).
"""
from __future__ import annotations

import json
import time
import struct
import urllib.request

import pytest

from mlps_simhost.drivers.base import DriverError
from mlps_simhost.drivers.composite import CompositeDriver
from mlps_simhost.drivers.reference import ReferenceQueueingDriver
from mlps_simhost.hub import Hub, serve as serve_hub
from mlps_simhost.profile import ProfileSession
from mlps_simhost.server import HostConfig, serve

from test_coarse_equivalence import random_events


@pytest.fixture()
def services():
    """Two reference services (primary, observer) on free ports."""
    started = []
    for name in ("primary", "observer"):
        cfg = HostConfig(name=name, suggested_level=name, driver="reference", slots=2)
        server, service, port = serve(cfg, "127.0.0.1:0")
        started.append((server, service, f"127.0.0.1:{port}"))
    yield {"primary": started[0][2], "observer": started[1][2], "services": [s for _, s, _ in started]}
    for server, service, _ in started:
        service.close_all()
        server.stop(0)


def _trace(session: ProfileSession, events) -> list:
    out = []
    for t, jobs in events:
        o = session.step(t, jobs)
        out.append(([(c.job_id, struct.pack("<d", c.time), c.queue_length) for c in o.completions],
                    [(s.job_id, s.queue_length) for s in o.submitted],
                    struct.pack("<d", o.clock), struct.pack("<d", o.next_event_time)))
    return out


def _composite(services, **extra) -> CompositeDriver:
    return CompositeDriver({"primary": {"endpoint": services["primary"]},
                            "observers": [{"endpoint": services["observer"], "prefix": "obs"}], **extra})


@pytest.mark.parametrize("profile", [1, 2])
def test_primary_results_unchanged_and_observer_mirrored(services, profile):
    events = random_events(7, n=600)
    alone = ProfileSession(ReferenceQueueingDriver(), profile)
    alone.open(1.08)
    want = _trace(alone, events)
    comp = _composite(services)
    session = ProfileSession(comp, profile)
    session.open(1.08)
    got = _trace(session, events)
    assert got == want, "the primary sees every call unchanged"
    jobs = sum(len(j) for _, j in events)
    obs = comp.observables()
    assert obs["obs.mirroredJobs"] == jobs and obs["obs.submitted"] == jobs
    assert obs["submitted"] == jobs                      # the primary's own observables keep their names
    assert 0 < obs["obs.completed"] <= jobs
    specs = {s.name for s in comp.observable_specs()}
    assert {"submitted", "obs.submitted", "obs.mirroredJobs"} <= specs
    session.close()
    assert all(s._sessions == {} for s in services["services"]), "the parts' instances are freed"


def test_state_transfer_goes_to_the_primary(services):
    events = random_events(3, n=200)
    src = ProfileSession(ReferenceQueueingDriver(), 2)
    src.open(1.0)
    _trace(src, events)
    state = src.get_state()
    comp = _composite(services)
    session = ProfileSession(comp, 2)
    session.open(1.0)
    session.set_state(state)
    assert session.get_state() == state
    assert comp.observers[0].clock == comp.clock == float(state.split()[1])
    nxt = session.step(comp.clock + 50.0, [(10_000, 2.0)])
    assert nxt.clock == pytest.approx(float(state.split()[1]) + 50.0)
    assert comp.observables()["obs.mirroredJobs"] == 1   # the observer starts empty at the state's time
    session.close()


def test_each_part_gets_its_descriptor():
    from mlps_simhost.drivers.composite import _Part, descriptor_bytes
    assert descriptor_bytes({}) == 16
    assert descriptor_bytes({"mlps.format.submitJob": "float64le:id,rawDemand,memBytes"}) == 24
    job = struct.pack("<ddd", 7.0, 1.5, 4096.0)
    assert _Part("renode", None, descriptor=16).job(job) == job[:16]       # as when the primary runs alone
    assert _Part("dramsys", None, descriptor=24).job(job) == job
    assert _Part("dramsys", None, descriptor=24).job(job[:16]) == job[:16]


def test_configuration_errors(services):
    with pytest.raises(DriverError, match="primary needs level or endpoint"):
        CompositeDriver({"observers": [{"endpoint": services["observer"]}]})
    with pytest.raises(DriverError, match="at least one observer"):
        CompositeDriver({"primary": {"endpoint": services["primary"]}})
    with pytest.raises(DriverError, match="prefixes must be unique"):
        CompositeDriver({"primary": {"endpoint": services["primary"]},
                         "observers": [{"endpoint": services["observer"], "prefix": "a"},
                                       {"endpoint": services["observer"], "prefix": "a"}]})
    with pytest.raises(DriverError, match="needs the hub"):
        CompositeDriver({"primary": {"level": "renode"}, "observers": [{"level": "dramsys"}]}, ).instantiate(True, {})
    bad = CompositeDriver({"primary": {"endpoint": services["primary"]},
                           "observers": [{"endpoint": "127.0.0.1:1", "prefix": "x"}]})
    with pytest.raises(DriverError):
        ProfileSession(bad, 2).open(1.0)
    assert all(s._sessions == {} for s in services["services"]), "a failed start frees the primary again"


def test_parts_are_leased_from_the_hub(services, tmp_path):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": [
        {"name": "p", "level": "primary", "endpoint": services["primary"], "slots": 1},
        {"name": "o", "level": "observer", "endpoint": services["observer"], "slots": 1}]}), encoding="utf-8")
    hub = Hub(reg, ttl=60.0, checker=lambda ep, to: {"properties": {}})
    hub.check_health()
    http = serve_hub(hub, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{http.server_address[1]}/api/v1/"
    try:
        comp = CompositeDriver({"hub": url, "primary": {"level": "primary"},
                                "observers": [{"level": "observer", "prefix": "obs"}]}, run_label="composite:t/0")
        session = ProfileSession(comp, 2)
        session.open(1.0)
        status = json.loads(urllib.request.urlopen(url + "status").read())
        held = {(l["level"], l["run"]) for l in status["leases"] if l["state"] == "granted"}
        assert held == {("primary", "composite:t/0"), ("observer", "composite:t/0")}
        session.step(5.0, [(1, 1.0)])
        session.close()
        status = json.loads(urllib.request.urlopen(url + "status").read())
        assert not [l for l in status["leases"] if l["state"] == "granted"], "released on close"
    finally:
        http.shutdown()


def test_composite_service_is_an_ordinary_simhost(services):
    """The composite as its own service: one endpoint, Simulator API v1 (here via the FMI 3 API driver)."""
    from mlps_simhost.drivers.remote import RemoteFmi3Driver

    cfg = HostConfig(name="Composite", suggested_level="primary-observer", driver="composite", slots=1,
                     composite={"primary": {"endpoint": services["primary"]},
                                "observers": [{"endpoint": services["observer"], "prefix": "obs"}]})
    server, service, port = serve(cfg, "127.0.0.1:0")
    try:
        events = random_events(11, n=300)
        alone = ProfileSession(ReferenceQueueingDriver(), 2)
        alone.open(1.0)
        want = _trace(alone, events)
        remote = RemoteFmi3Driver(f"127.0.0.1:{port}")
        session = ProfileSession(remote, 2)
        session.open(1.0)
        assert _trace(session, events) == want
        assert remote.observables()["obs.mirroredJobs"] == sum(len(j) for _, j in events)
        session.close()
        assert service._sessions == {} and all(s._sessions == {} for s in services["services"])
    finally:
        service.close_all()
        server.stop(0)


def test_failed_open_frees_the_driver():
    """X21 review: a session whose open fails after instantiate closes its driver (child, part leases)."""
    import grpc

    from mlps.simulator.v1 import simulator_pb2 as pb
    from mlps_simhost.server import SimulatorService

    closed = []

    class Failing(ReferenceQueueingDriver):
        def exit_initialization_mode(self):
            raise DriverError("broken part")

        def close(self):
            closed.append(True)
            super().close()

    svc = SimulatorService(HostConfig(name="x", driver="reference", slots=1))
    svc._new_driver = lambda slot: Failing()

    class Ctx:
        def abort(self, code, msg):
            raise RuntimeError(f"{code}: {msg}")

    with pytest.raises(RuntimeError, match="broken part"):
        svc.Open(pb.OpenRequest(processing_rate=1.0), Ctx())
    assert closed == [True] and svc._sessions == {} and svc.reserve() is not None


def _hub(tmp_path, entries, ttl=60.0):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": entries, "defaults": [e["name"] for e in entries]}), encoding="utf-8")
    hub = Hub(reg, ttl=ttl, checker=lambda ep, to: {"properties": {}})
    hub.check_health()
    return hub


def test_hub_grants_a_composite_only_with_free_part_slots(tmp_path):
    hub = _hub(tmp_path, [{"name": "renode", "level": "renode", "endpoint": "localhost:1", "slots": 1},
                          {"name": "dramsys", "level": "dramsys", "endpoint": "localhost:2", "slots": 1},
                          {"name": "comp", "level": "comp", "endpoint": "localhost:3", "slots": 2,
                           "parts": ["renode", "dramsys"]}])
    a = hub.acquire("renode", "run-a")                        # renode taken by an ordinary run
    c = hub.acquire("comp", "run-c")
    assert a.state == "granted" and c.state == "queued", "no free renode slot for the composite's primary"
    hub.release(a.id)
    assert c.state == "granted"
    other = hub.acquire("renode", "run-b")                    # the free renode slot is promised to the composite
    assert other.state == "queued"
    part = hub.acquire("renode", "composite:comp/0")          # the composite's own part comes first
    assert part.state == "granted" and other.state == "queued"
    dpart = hub.acquire("dramsys", "composite:comp/0")
    assert dpart.state == "granted"
    hub.release(part.id)
    assert other.state == "queued", "the slot stays promised while the composite holds its own lease"
    hub.release(c.id)
    assert other.state == "granted", "after the composite ended, the queue moves on"


def test_lost_part_lease_fails_the_instance(services, tmp_path):
    from mlps_simhost.drivers.composite import HubLease

    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": [
        {"name": "p", "level": "primary", "endpoint": services["primary"], "slots": 1},
        {"name": "o", "level": "observer", "endpoint": services["observer"], "slots": 1}],
        "defaults": ["p", "o"]}), encoding="utf-8")
    hub = Hub(reg, ttl=8.0, checker=lambda ep, to: {"properties": {}})
    hub.check_health()
    http = serve_hub(hub, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{http.server_address[1]}"     # MLPS_HUB style: without /api/v1
    try:
        lease = HubLease(base, "primary", "composite:t/0", 10)
        assert lease.hub.endswith("/api/v1/") and lease.endpoint == services["primary"]
        comp = CompositeDriver({"hub": base, "primary": {"level": "primary"},
                                "observers": [{"level": "observer", "prefix": "obs"}]}, run_label="composite:t/1")
        lease.release()
        session = ProfileSession(comp, 2)
        session.open(1.0)
        hub.release(comp.observers[0].lease.id)               # the hub forgets the observer's lease
        deadline = time.time() + 10
        while comp.observers[0].lease.lost is None and time.time() < deadline:
            time.sleep(0.2)
        assert comp.observers[0].lease.lost
        with pytest.raises(DriverError, match="no longer known|is released"):
            session.step(5.0, [(1, 1.0)])
        session.close()
    finally:
        http.shutdown()
