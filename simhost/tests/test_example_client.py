"""Example client (simhost/examples/fmi_client.py): lease, FMI 3.0 over gRPC, state moved to a
second instance, fingerprint equal to the local reference driver."""
from __future__ import annotations

import importlib.util
import json
import sys

import pytest

from mlps_simhost.hub import DEFAULT_REGISTRY, Hub, serve as serve_hub
from mlps_simhost.server import HostConfig, serve as serve_simhost

from conftest import COARSE_TOKEN, ROOT

_SPEC = importlib.util.spec_from_file_location("fmi_client", ROOT / "simhost" / "examples" / "fmi_client.py")
fmi_client = importlib.util.module_from_spec(_SPEC)
sys.modules["fmi_client"] = fmi_client   # dataclasses look the module up while it executes
_SPEC.loader.exec_module(fmi_client)


@pytest.fixture()
def reference_host():
    cfg = HostConfig(name="Ref", suggested_level="coarse", driver="reference", slots=1)
    server, service, port = serve_simhost(cfg, "127.0.0.1:0")
    yield f"127.0.0.1:{port}"
    service.close_all()
    server.stop(0)


@pytest.fixture()
def fmu_host(coarse_library):
    cfg = HostConfig(name="MlpsQueueingRs", suggested_level="coarse", driver="fmi3", slots=1,
                     fmi3={"library": str(coarse_library), "model_identifier": "MlpsQueueingRs",
                           "instantiation_token": COARSE_TOKEN})
    server, service, port = serve_simhost(cfg, "127.0.0.1:0")
    yield f"127.0.0.1:{port}"
    service.close_all()
    server.stop(0)


def _hub(tmp_path, endpoint):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": [{"name": "coarse", "level": "coarse", "endpoint": endpoint,
                                               "slots": 1}],
                               "defaults": [e["name"] for e in DEFAULT_REGISTRY]}), encoding="utf-8")
    hub = Hub(reg, checker=lambda ep, to: {"properties": {}})
    hub.check_health()
    server = serve_hub(hub, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_workload_is_seeded():
    assert fmi_client.workload(3, 50) == fmi_client.workload(3, 50)
    assert fmi_client.workload(3, 50) != fmi_client.workload(4, 50)
    assert sum(len(j) for _, j in fmi_client.workload(3, 50)) == 50


def test_workload_until_a_simulated_time():
    """--until: events up to that time, the same prefix as the job-count workload of the seed."""
    w = fmi_client.workload(3, 0, until=50.0)
    assert w and w[-1][0] <= 50.0
    assert w == fmi_client.workload(3, 1000)[:len(w)]
    assert fmi_client.workload(3, 1000)[len(w)][0] > 50.0


def test_via_hub_with_one_slot_equals_reference(tmp_path, reference_host, capsys):
    """One slot only: the client must give the slot back before it takes the second one."""
    server, base = _hub(tmp_path, reference_host)
    try:
        out = tmp_path / "r.json"
        rc = fmi_client.main(["--hub", base, "--level", "coarse", "--jobs", "200", "--check", "reference",
                              "--wait", "20", "--json", str(out)])
        assert rc == 0, capsys.readouterr().out
        r = json.loads(out.read_text())
        assert r["identical"] and r["result"]["instances"] == 2
        assert r["result"]["completions"] == 200
        assert r["result"]["stats"]["calls"] > 1000
        assert 0 < r["result"]["startup_s"] < r["result"]["wall_s"]
        assert r["wallPerSimS"] > 0 and r["overheadUsPerCall"] > 0
        assert hub_leases(base) == [], "all leases released"
    finally:
        server.shutdown()


def test_c_fmu_over_grpc_equals_reference_also_after_moving_the_state(fmu_host):
    """The C build of the queueing model over the FMI 3.0 interface, its state moved halfway into a
    second instance, gives the same bytes as the pure-Python reference driver."""
    assert fmi_client.main(["--endpoint", fmu_host, "--jobs", "300", "--seed", "2",
                            "--check", "reference"]) == 0


def test_repeat_check_and_no_migration(reference_host):
    assert fmi_client.main(["--endpoint", reference_host, "--jobs", "120", "--no-migrate",
                            "--check", "repeat"]) == 0


def test_migration_does_not_change_the_result(reference_host):
    events = fmi_client.workload(5, 150)
    a = fmi_client.run(fmi_client.reference_opener(), events, 1.0, migrate=False)
    b = fmi_client.run(fmi_client.reference_opener(), events, 1.0, migrate=True)
    assert (a.fingerprint, a.instances, b.instances) == (b.fingerprint, 1, 2)


def hub_leases(base):
    import urllib.request
    with urllib.request.urlopen(base + "/api/v1/status", timeout=10) as r:
        return json.loads(r.read())["leases"]


def test_three_clients_waiting_for_one_slot_get_the_bytes_of_one_client(tmp_path, reference_host):
    """Three clients lease the only slot of a service concurrently; each waits while another holds it,
    moves its state to a new lease halfway, and still gets the same fingerprint as one client alone."""
    import threading
    from types import SimpleNamespace

    server, base = _hub(tmp_path, reference_host)
    try:
        events = fmi_client.workload(7, 150)
        alone = fmi_client.run(fmi_client.reference_opener(), events, 1.0, migrate=True)
        results, errors = {}, []

        def client(i: int) -> None:
            try:
                stats = fmi_client.CallStats()
                args = SimpleNamespace(endpoint=None, hub=base, level="coarse", run=f"concurrent-{i}", wait=60.0)
                opener = fmi_client.remote_opener(args, stats)
                results[i] = fmi_client.run(opener, events, 1.0, migrate=True)
            except Exception as e:  # noqa: BLE001 - reported by the assertion below
                errors.append(e)

        threads = [threading.Thread(target=client, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        assert not errors, errors
        assert sorted(results) == [0, 1, 2]
        assert {r.fingerprint for r in results.values()} == {alone.fingerprint}
        assert hub_leases(base) == [], "all leases released"
    finally:
        server.shutdown()
