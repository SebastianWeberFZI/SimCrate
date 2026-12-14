"""Simulator hub: allocation, queue, expiry, remaining time, REST, health via gRPC."""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from mlps_simhost.hub import DEFAULT_REGISTRY, Hub, HubError, serve
from mlps_simhost.server import HostConfig, serve as serve_simhost


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def make_hub(tmp_path, entries, clock=None, checker=None, ttl=60.0):
    reg = tmp_path / "registry.json"
    # all built-in entries count as known: the hub of a test has exactly ``entries``
    reg.write_text(json.dumps({"simulators": entries, "defaults": [e["name"] for e in DEFAULT_REGISTRY]}),
                   encoding="utf-8")
    hub = Hub(reg, ttl=ttl, checker=checker or (lambda ep, to: {"properties": {}}), clock=clock or Clock())
    hub.check_health()
    return hub


ENTRIES = [
    {"name": "coarse", "level": "coarse", "endpoint": "localhost:50051", "slots": 2},
    {"name": "renode", "level": "renode", "endpoint": "localhost:50053", "slots": 1},
]


def test_plaetze_und_fifo(tmp_path):
    hub = make_hub(tmp_path, ENTRIES)
    a = hub.acquire("renode", "run-a")
    b = hub.acquire("renode", "run-b")
    c = hub.acquire("renode", "run-c")
    assert (a.state, b.state, c.state) == ("granted", "queued", "queued")
    assert a.endpoint == "localhost:50053"
    assert hub.lease_view(c)["position"] == 2
    hub.release(a.id)
    assert b.state == "granted" and c.state == "queued", "FIFO: b before c"
    hub.release(c.id)                       # withdraw the queued request
    assert c.state == "cancelled"
    lv = {l["level"]: l for l in hub.status()["levels"]}
    assert lv["renode"] == {"level": "renode", "slots": 1, "busy": 1, "queued": 0, "instances": 1, "reachable": 1}


def test_mehrere_plaetze_je_instanz(tmp_path):
    hub = make_hub(tmp_path, ENTRIES)
    leases = [hub.acquire("coarse", f"run-{i}") for i in range(3)]
    assert [l.state for l in leases] == ["granted", "granted", "queued"]


def test_verteilung_auf_instanzen(tmp_path):
    entries = ENTRIES + [{"name": "renode-2", "level": "renode", "endpoint": "otherhost:50053", "slots": 1}]
    hub = make_hub(tmp_path, entries)
    a, b = hub.acquire("renode", "a"), hub.acquire("renode", "b")
    assert {a.instance, b.instance} == {"renode", "renode-2"}


def test_unbekanntes_level_und_gesperrte_instanz(tmp_path):
    hub = make_hub(tmp_path, ENTRIES)
    with pytest.raises(HubError) as e:
        hub.acquire("gem5", "x")
    assert e.value.status == 404
    hub.put_instance("renode", {"level": "renode", "endpoint": "localhost:50053", "slots": 0})
    assert hub.acquire("renode", "x").state == "queued", "slots 0 blocks the instance"


def test_nicht_erreichbar_wartet(tmp_path):
    down = {"localhost:50053"}

    def checker(ep, to):
        if ep in down:
            raise ConnectionError("unreachable")
        return {"properties": {}}

    hub = make_hub(tmp_path, ENTRIES, checker=checker)
    lease = hub.acquire("renode", "x")
    assert lease.state == "queued"
    down.clear()
    hub.check_health()
    assert lease.state == "granted", "granted as soon as the service answers"


def test_gemeldete_plaetze(tmp_path):
    entries = [{"name": "detailed", "level": "detailed", "endpoint": "localhost:50052"}]
    hub = make_hub(tmp_path, entries, checker=lambda ep, to: {"properties": {"slots": "3", "sessions": "1"}})
    sim = hub.simulators()[0]
    assert (sim["capacity"], sim["sessions"]) == (3, 1)


def test_verfall_ohne_lebenszeichen(tmp_path):
    clock = Clock()
    hub = make_hub(tmp_path, ENTRIES, clock=clock, ttl=30)
    a = hub.acquire("renode", "a")
    b = hub.acquire("renode", "b")
    clock.now += 20
    hub.heartbeat(b.id, {})                 # b reports, a does not
    clock.now += 15
    assert hub.expire() == [a.id]
    assert a.state == "expired" and b.state == "granted"
    with pytest.raises(HubError) as e:
        hub.heartbeat(a.id, {})
    assert e.value.status == 410


def test_restzeit_aus_fortschritt(tmp_path):
    clock = Clock()
    hub = make_hub(tmp_path, ENTRIES, clock=clock)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock.now))
    lease = hub.acquire("coarse", "a", {"runStarted": started, "simEnd": 150000})
    clock.now += 100
    hub.heartbeat(lease.id, {"t": 50000})
    view = hub.lease_view(lease)
    assert view["progress"] == pytest.approx(1 / 3)
    assert view["etaS"] == pytest.approx(200.0)


def test_new_builtin_entries_are_added_once(tmp_path):
    """X21: a registry file from before gets the built-in entries added since (renode_dramsys), once."""
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": [{"name": "coarse", "level": "coarse", "endpoint": "localhost:50051"}]}),
                   encoding="utf-8")
    hub = Hub(reg, checker=None)
    assert set(hub.instances) == {"coarse", "renode_dramsys"}     # the legacy defaults the user removed stay away
    assert json.loads(reg.read_text(encoding="utf-8"))["defaults"] == sorted(e["name"] for e in DEFAULT_REGISTRY)
    hub.delete_instance("renode_dramsys")
    assert set(Hub(reg, checker=None).instances) == {"coarse"}, "removed by the user: not added again"


def test_renamed_builtin_entry_is_migrated(tmp_path):
    """The composite level of X21 was renamed (renode-dramsys -> renode_dramsys: a level is a name of the
    policy language); a registry file with the old entry gets the new name, a removed one stays removed."""
    reg = tmp_path / "registry.json"
    names = [e["name"] for e in DEFAULT_REGISTRY if e["name"] != "renode_dramsys"] + ["renode-dramsys"]
    reg.write_text(json.dumps({"simulators": [
        {"name": "coarse", "level": "coarse", "endpoint": "localhost:50051"},
        {"name": "renode-dramsys", "level": "renode-dramsys", "endpoint": "localhost:50057", "slots": 2}],
        "defaults": names}), encoding="utf-8")
    hub = Hub(reg, checker=None)
    assert set(hub.instances) == {"coarse", "renode_dramsys"}
    inst = hub.instances["renode_dramsys"]
    assert inst.level == "renode_dramsys" and inst.slots == 2, "the user's settings are kept"
    saved = json.loads(reg.read_text(encoding="utf-8"))
    assert [e["name"] for e in saved["simulators"]] == ["coarse", "renode_dramsys"]
    reg.write_text(json.dumps({"simulators": [{"name": "coarse", "level": "coarse", "endpoint": "localhost:50051"}],
                               "defaults": names}), encoding="utf-8")
    assert set(Hub(reg, checker=None).instances) == {"coarse"}, "removed under the old name: stays removed"


def test_registry_wird_gespeichert(tmp_path):
    hub = make_hub(tmp_path, ENTRIES)
    hub.put_instance("gem5", {"level": "gem5", "endpoint": "localhost:50055", "slots": 1, "cost": 1000})
    hub2 = Hub(tmp_path / "registry.json", checker=None)
    assert set(hub2.instances) == {"coarse", "renode", "gem5"}
    with pytest.raises(HubError):
        hub.put_instance("bad", {"level": "x", "endpoint": "no-port"})
    lease = hub.acquire("renode", "a")
    assert lease.state == "granted"
    with pytest.raises(HubError) as e:
        hub.delete_instance("renode")
    assert e.value.status == 409, "do not delete a busy instance"


def _call(base, method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def test_rest_und_long_poll(tmp_path):
    hub = make_hub(tmp_path, ENTRIES)
    server = serve(hub, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{server.server_address[1]}/api/v1"
    try:
        assert _call(base, "GET", "/info")[1]["name"] == "mlps-hub"
        st, a = _call(base, "POST", "/leases", {"level": "renode", "run": "a"})
        assert (st, a["state"], a["endpoint"]) == (200, "granted", "localhost:50053")
        st, b = _call(base, "POST", "/leases", {"level": "renode", "run": "b"})
        assert (st, b["state"], b["position"]) == (202, "queued", 1)
        # long poll: b waits, a releases after 0.3 s
        threading.Timer(0.3, lambda: _call(base, "DELETE", f"/leases/{a['id']}")).start()
        t0 = time.time()
        st, b2 = _call(base, "GET", f"/leases/{b['id']}?wait=10")
        assert b2["state"] == "granted" and 0.2 < time.time() - t0 < 5
        st, p = _call(base, "PUT", f"/leases/{b['id']}", {"t": 10.0, "simEnd": 100.0})
        assert p["progress"] == pytest.approx(0.1)
        status = _call(base, "GET", "/status")[1]
        assert [l["run"] for l in status["leases"]] == ["b"]
        assert status["recent"][0]["run"] == "a"
        assert _call(base, "POST", "/leases", {"level": "nope", "run": "x"})[0] == 404
        assert _call(base, "PUT", "/simulators/x", {"level": "x", "endpoint": "bad"})[0] == 400
    finally:
        server.shutdown()


def test_gesundheit_per_grpc(tmp_path):
    cfg = HostConfig(name="Ref", suggested_level="coarse", driver="reference", slots=2)
    grpc_server, service, port = serve_simhost(cfg, "127.0.0.1:0")
    try:
        entries = [{"name": "coarse", "level": "coarse", "endpoint": f"127.0.0.1:{port}"},
                   {"name": "gone", "level": "gone", "endpoint": "127.0.0.1:1"}]
        reg = tmp_path / "registry.json"
        reg.write_text(json.dumps({"simulators": entries}), encoding="utf-8")
        hub = Hub(reg)
        hub.check_health(timeout=2.0)
        sims = {s["name"]: s for s in hub.simulators()}
        assert sims["coarse"]["reachable"] is True
        assert sims["coarse"]["capacity"] == 2, "slots from Describe"
        assert sims["coarse"]["info"]["name"] == "Ref"
        assert sims["gone"]["reachable"] is False
    finally:
        grpc_server.stop(0)


def test_simhost_begrenzt_sitzungen():
    import grpc

    from mlps.simulator.v1 import simulator_pb2 as pb
    from mlps.simulator.v1 import simulator_pb2_grpc as pb_grpc

    cfg = HostConfig(name="Ref", suggested_level="coarse", driver="reference", slots=1)
    grpc_server, service, port = serve_simhost(cfg, "127.0.0.1:0")
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as ch:
            stub = pb_grpc.ResourceSimulatorStub(ch)
            sid = stub.Open(pb.OpenRequest(processing_rate=1.0)).session_id
            assert stub.Describe(pb.DescribeRequest()).properties["sessions"] == "1"
            with pytest.raises(grpc.RpcError) as e:
                stub.Open(pb.OpenRequest(processing_rate=1.0))
            assert e.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            stub.Close(pb.SessionRef(session_id=sid))
            stub.Close(pb.SessionRef(session_id=stub.Open(pb.OpenRequest(processing_rate=1.0)).session_id))
    finally:
        grpc_server.stop(0)


def test_platz_im_kommando():
    from mlps_simhost.server import slot_command

    lp = {"command": ["java", "-Dport={slot_port}", "-Dslot={slot}", "Main"], "slot_port": {"base": 3579, "step": 16}}
    assert slot_command(lp, 0) == ["java", "-Dport=3579", "-Dslot=0", "Main"]
    assert slot_command(lp, 2) == ["java", "-Dport=3611", "-Dslot=2", "Main"]
    assert slot_command({"command": ["x", "{slot}"]}, 1) == ["x", "1"]


def test_plaetze_werden_wiederverwendet():
    import grpc

    from mlps.simulator.v1 import simulator_pb2 as pb
    from mlps.simulator.v1 import simulator_pb2_grpc as pb_grpc

    cfg = HostConfig(name="Ref", suggested_level="coarse", driver="reference", slots=3)
    grpc_server, service, port = serve_simhost(cfg, "127.0.0.1:0")
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as ch:
            stub = pb_grpc.ResourceSimulatorStub(ch)
            a, b, c = (stub.Open(pb.OpenRequest(processing_rate=1.0)).session_id for _ in range(3))
            assert sorted(service._slot_of.values()) == [0, 1, 2]
            stub.Close(pb.SessionRef(session_id=b))
            d = stub.Open(pb.OpenRequest(processing_rate=1.0)).session_id
            assert service._slot_of[d] == 1, "a freed slot is assigned again"
            for sid in (a, c, d):
                stub.Close(pb.SessionRef(session_id=sid))
            assert service._slot_of == {}
    finally:
        grpc_server.stop(0)


def test_repeated_request_gets_the_same_lease(tmp_path):
    """E58: a client that lost the answer repeats the request with the same key."""
    hub = make_hub(tmp_path, ENTRIES)
    a = hub.acquire("renode", "run-a", {"request": "k1"})
    again = hub.acquire("renode", "run-a", {"request": "k1"})
    assert again.id == a.id and a.state == "granted"
    b = hub.acquire("renode", "run-b", {"request": "k1"})     # another run: its own lease
    assert b.id != a.id and b.state == "queued"
    c = hub.acquire("renode", "run-a", {"request": "k2"})     # another key: a new request
    assert c.id != a.id and c.state == "queued"
    hub.release(a.id)
    d = hub.acquire("renode", "run-a", {"request": "k1"})     # the old lease has ended
    assert d.id != a.id
    assert hub.acquire("renode", "run-a").id not in (a.id, d.id), "without a key every request is new"


def test_accept_queue_holds_a_burst(tmp_path):
    """E58: the HTTP server keeps more than socketserver's 5 connections waiting."""
    from mlps_simhost.hub import HubHTTPServer
    assert HubHTTPServer.request_queue_size >= 64

