"""X22 (E54): several sim host processes per service, handed out by the hub."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import grpc
import pytest

from mlps.simulator.v1 import simulator_pb2 as pb
from mlps.simulator.v1 import simulator_pb2_grpc as pb_grpc
from mlps_simhost.hub import Hub
from mlps_simhost.server import HostConfig, SimulatorService, WorkerLayout, worker_layout

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc, PR_SET_PDEATHSIG")
DEFAULTS = ["coarse", "detailed", "renode", "dramsys", "gem5", "renode_dramsys"]


def test_layout_divides_slots_and_ports():
    c = HostConfig(driver="reference", port=50051, slots=8, workers=3)
    layouts = [worker_layout(c, {"MLPS_WORKER_INDEX": str(i)}) for i in range(3)]
    assert [l.port for l in layouts] == [50051, 50151, 50251]
    assert [l.slots for l in layouts] == [3, 3, 2] and [l.slot_offset for l in layouts] == [0, 3, 6]
    assert layouts[0].ports == (50051, 50151, 50251)
    # the environment wins; never more workers than slots; a functional simulator stays one process
    assert worker_layout(c, {"MLPS_WORKERS": "8", "MLPS_SLOTS": "5"}).count == 5
    assert worker_layout(c, {"MLPS_WORKERS": "1"}).count == 1
    unlimited = worker_layout(HostConfig(driver="reference", workers=2), {"MLPS_WORKER_INDEX": "1"})
    assert unlimited.slots == 0 and unlimited.slot_offset == 100
    with pytest.raises(ValueError):
        worker_layout(c, {"MLPS_WORKER_INDEX": "3"})
    with pytest.raises(ValueError):
        worker_layout(c, {"MLPS_WORKERS": "0"})


def test_worker_numbers_its_slots_on_and_names_the_others():
    layout = WorkerLayout(count=3, index=1, port=50151, slots=2, slot_offset=3, ports=(50051, 50151, 50251))
    svc = SimulatorService(HostConfig(name="ref", driver="reference"), layout)
    seen = []
    factory = svc._new_driver
    svc._new_driver = lambda slot: (seen.append(slot), factory(slot))[1]
    assert svc.slots == 2 and svc.new_driver(0) is not None and seen == [3]
    props = svc.info(with_resources=False).properties
    assert props["mlps.worker"] == "1/3" and "mlps.workers" not in props and props["slots"] == "2"
    first = SimulatorService(HostConfig(name="ref", driver="reference"),
                             WorkerLayout(count=3, index=0, port=50051, slots=3, ports=(50051, 50151, 50251)))
    assert first.info(with_resources=False).properties["mlps.workers"] == "50151,50251"
    single = SimulatorService(HostConfig(name="ref", driver="reference", slots=2))
    assert "mlps.workers" not in single.info(with_resources=False).properties


def _free_port_block() -> int:
    """A port p with p and p + 100 free (worker 0 and worker 1)."""
    for _ in range(50):
        with socket.socket() as a, socket.socket() as b:
            a.bind(("127.0.0.1", 0))
            port = a.getsockname()[1]
            if port + 100 >= 65536:
                continue
            try:
                b.bind(("127.0.0.1", port + 100))
            except OSError:
                continue
            return port
    raise RuntimeError("no free ports")


def _describe(port: int, timeout: float = 1.0):
    with grpc.insecure_channel(f"127.0.0.1:{port}") as ch:
        return pb_grpc.ResourceSimulatorStub(ch).Describe(pb.DescribeRequest(), timeout=timeout)


def _wait_describe(port: int, deadline_s: float = 40.0):
    end = time.monotonic() + deadline_s
    while True:
        try:
            return _describe(port)
        except grpc.RpcError:
            if time.monotonic() > end:
                raise
            time.sleep(0.2)


def _children(pid: int) -> list[int]:
    out = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                stat = Path(f"/proc/{entry}/stat").read_text()
            except OSError:
                continue
            if int(stat[stat.rfind(")") + 2:].split()[1]) == pid:
                out.append(int(entry))
    return sorted(out)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:   # a zombie (ended, not yet waited for by its parent) counts as gone
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


@linux
def test_workers_run_restart_and_end_with_worker_zero():
    port = _free_port_block()
    src = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ, MLPS_WORKERS="2", MLPS_SLOTS="3",
               PYTHONPATH=os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH")])))
    main = subprocess.Popen([sys.executable, "-m", "mlps_simhost", "--driver", "reference", "--bind", "127.0.0.1",
                             "--port", str(port)], env=env)
    try:
        first = _wait_describe(port)
        second = _wait_describe(port + 100)
        assert first.properties["mlps.workers"] == str(port + 100) and first.properties["slots"] == "2"
        assert second.properties["mlps.worker"] == "1/2" and second.properties["slots"] == "1"
        res = json.loads(second.properties["mlps.resources"])
        children = _children(main.pid)
        assert len(children) == 1, children
        worker_pid = children[0]
        assert res["simhost"]["cpuS"] >= 0
        # a worker that ends is started again
        os.kill(worker_pid, signal.SIGKILL)
        end = time.monotonic() + 40   # restart pause 5 s plus the start of a Python process on a busy runner
        while True:
            children = [c for c in _children(main.pid) if c != worker_pid and _pid_alive(c)]
            if children:
                break
            assert time.monotonic() < end, "worker was not started again"
            time.sleep(0.2)
        restarted = children[0]
        assert _wait_describe(port + 100).properties["mlps.worker"] == "1/2"
        # the workers end with worker 0, even when it is killed
        main.kill()
        main.wait(timeout=10)
        end = time.monotonic() + 30   # SIGTERM, then the worker's orderly shutdown (gRPC grace 2 s)
        while _pid_alive(restarted):
            assert time.monotonic() < end, "worker outlived worker 0"
            time.sleep(0.2)
    finally:
        if main.poll() is None:
            main.kill()
            main.wait()


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _hub(tmp_path, checker, entries):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": entries, "defaults": DEFAULTS}), encoding="utf-8")
    return Hub(reg, checker=checker, clock=Clock()), reg


def _worker_checker(state):
    """A sim host on x:60051 with workers on the ports in state["workers"], each with state["slots"]."""
    def checker(endpoint, timeout):
        if endpoint in state["down"]:
            raise ConnectionError("unreachable")
        props = {"slots": str(state.get("slots", 1)), "sessions": "0"}
        ports = [p for p in state["workers"].split(",") if p]
        n = len(ports) + 1
        if endpoint == "x:60051":
            props["mlps.workers"] = state["workers"]
            if ports:
                props["mlps.worker"] = f"0/{n}"
        elif endpoint.split(":")[1] in ports:
            props["mlps.worker"] = state.get("identity", {}).get(endpoint) or f"{ports.index(endpoint.split(':')[1]) + 1}/{n}"
        return {"name": state.get("names", {}).get(endpoint, "Sim"), "properties": props}
    return checker


def test_hub_hands_sessions_out_over_the_workers(tmp_path):
    state = {"workers": "60151,60251", "down": set()}
    checker = _worker_checker(state)

    hub, reg = _hub(tmp_path, checker, [{"name": "c", "level": "coarse", "endpoint": "x:60051"}])
    hub.check_health()
    inst = hub.instances["c"]
    assert [w.endpoint for w in inst.workers] == ["x:60151", "x:60251"]
    assert all(w.reachable for w in inst.workers), "new workers are checked in the same round"
    assert inst.capacity() == 3
    leases = [hub.acquire("coarse", f"r{i}", {}) for i in range(4)]
    assert [l.state for l in leases] == ["granted", "granted", "granted", "queued"]
    assert sorted(l.endpoint for l in leases[:3]) == ["x:60051", "x:60151", "x:60251"]
    view = hub.simulators()[0]
    assert view["capacity"] == 3 and view["busy"] == 3
    assert [(w["endpoint"], w["busy"]) for w in view["workers"]] == [("x:60151", 1), ("x:60251", 1)]
    saved = json.loads(reg.read_text(encoding="utf-8"))["simulators"][0]
    assert "workers" not in saved, "workers are learned, never saved"
    # the freed slot of a worker goes to the waiting run
    freed = next(l for l in leases if l.endpoint == "x:60251")
    hub.release(freed.id)
    assert hub.leases[leases[3].id].state == "granted" and hub.leases[leases[3].id].endpoint == "x:60251"
    # an unreachable worker takes no new sessions and leaves the capacity
    state["down"].add("x:60151")
    hub.check_health()
    assert inst.capacity() == 2
    for lease in list(hub.leases.values()):
        hub.release(lease.id)
    got = [hub.acquire("coarse", f"s{i}", {}) for i in range(3)]
    assert [l.endpoint for l in got[:2]] == ["x:60051", "x:60251"] and got[2].state == "queued"
    # a sim host that names no workers any more: they are dropped
    state["workers"] = ""
    hub.check_health()
    assert inst.workers == [] and inst.capacity() == 1


def test_hub_counts_the_relaying_of_the_sim_host(tmp_path):
    """E54: a session with a child process gets its share of the sim host that relays its calls."""
    readings = []

    def checker(endpoint, timeout):
        return {"properties": {"slots": "2", "mlps.resources": json.dumps(readings[-1])}}

    hub, _ = _hub(tmp_path, checker, [{"name": "d", "level": "detailed", "endpoint": "x:1"}])
    for i in range(4):
        readings.append({"host": {"t": 10.0 * i, "cores": 8}, "simhost": {"cpuS": 6.0 * i, "rssMB": 40.0},
                         "sessions": [{"slot": s, "processes": 1, "cpuS": 1.0 * i, "rssMB": 200.0, "root": f"{s}:1"}
                                      for s in (0, 1)]})
        hub.check_health()
    prof = hub.profiles["detailed"]
    # child 0.1 cores, plus 0.6 cores of the sim host shared by two sessions
    assert prof["coresPerSession"] == pytest.approx(0.4)
    sess = hub.simulators()[0]["resources"]["sessions"]
    assert [s["relayCores"] for s in sess] == [0.3, 0.3] and [s["cores"] for s in sess] == [0.4, 0.4]
    # a reading in which the number of sessions changed has no own relay figure: the last one is used
    readings.append({"host": {"t": 40.0, "cores": 8}, "simhost": {"cpuS": 30.0, "rssMB": 40.0},
                     "sessions": [{"slot": 0, "processes": 1, "cpuS": 4.0, "rssMB": 200.0, "root": "0:1"}]})
    hub.check_health()
    assert hub.simulators()[0]["resources"]["sessions"][0]["relayCores"] == 0.3


def test_fixed_slots_never_overbook_a_process(tmp_path):
    """E54 review: with slots set on the instance, an unreachable worker's slot is not handed to
    worker 0 (whose sim host would refuse the second session), and a lease on an unreachable worker
    blocks only that worker."""
    state = {"workers": "60151,60251", "down": set()}
    hub, _ = _hub(tmp_path, _worker_checker(state),
                  [{"name": "c", "level": "coarse", "endpoint": "x:60051", "slots": 3}])
    state["down"].add("x:60251")
    hub.check_health()
    got = [hub.acquire("coarse", f"r{i}", {}) for i in range(3)]
    assert [l.endpoint for l in got[:2]] == ["x:60051", "x:60151"] and got[2].state == "queued"
    # worker 2 comes back: the waiting run gets it
    state["down"].clear()
    hub.check_health()
    assert hub.leases[got[2].id].state == "granted" and hub.leases[got[2].id].endpoint == "x:60251"
    # worker 2 misses a check while it holds a session: worker 0's free slot is still handed out
    hub.release(got[0].id)
    state["down"].add("x:60251")
    hub.check_health()
    nxt = hub.acquire("coarse", "r9", {})
    assert nxt.state == "granted" and nxt.endpoint == "x:60051"


def test_unlimited_processes_share_the_sessions(tmp_path):
    """E54 review: processes that report unlimited slots (0) get sessions by their number of sessions."""
    state = {"workers": "60151,60251,60351", "down": set(), "slots": 0}
    hub, _ = _hub(tmp_path, _worker_checker(state),
                  [{"name": "c", "level": "coarse", "endpoint": "x:60051", "slots": 8}])
    hub.check_health()
    got = [hub.acquire("coarse", f"r{i}", {}) for i in range(8)]
    ends = [l.endpoint for l in got]
    assert all(l.state == "granted" for l in got)
    assert sorted(ends.count(e) for e in set(ends)) == [2, 2, 2, 2]


def test_a_port_that_answers_as_another_service_is_no_worker(tmp_path):
    """E54 review: a worker endpoint must answer as that worker of the same sim host."""
    state = {"workers": "60151", "down": set(), "names": {"x:60151": "Other"}}
    hub, _ = _hub(tmp_path, _worker_checker(state), [{"name": "c", "level": "coarse", "endpoint": "x:60051"}])
    hub.check_health()
    worker = hub.instances["c"].workers[0]
    assert worker.reachable is False and "not as worker 1/2 of c" in worker.error
    state["names"] = {}
    state["identity"] = {"x:60151": "1/3"}
    hub.check_health()
    assert hub.instances["c"].workers[0].reachable is False
    state["identity"] = {}
    hub.check_health()
    assert hub.instances["c"].workers[0].reachable is True


def test_a_failed_restart_is_tried_again(monkeypatch):
    """E54 review: a worker that cannot be started again (fork fails) is retried; nothing else dies."""
    from mlps_simhost import workers as wmod

    class Done:
        pid = 999_999_999

        def poll(self):
            return 1

    w = wmod.Workers(2, [], restart_delay_s=0.0)
    w._procs[1] = Done()
    calls = []

    def spawn(index):
        calls.append(index)
        if len(calls) == 1:
            raise OSError(11, "Resource temporarily unavailable")
        w._procs[index] = type("Alive", (), {"pid": 1, "poll": lambda self: None})()

    monkeypatch.setattr(w, "_spawn", spawn)
    w.check()
    assert calls == [1] and w.restarts == 0
    w.check()
    assert calls == [1, 1] and w.restarts == 1
