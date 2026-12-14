"""X22: resource use per session (processes from /proc), learned per level in the hub."""
from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest

from mlps_simhost import resources
from mlps_simhost.hub import Hub
from mlps_simhost.server import HostConfig, SimulatorService

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")


@linux
def test_usage_of_a_process_tree():
    # a child that starts a grandchild which burns CPU for a moment
    code = ("import subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'x = bytearray(30 * 2**20); import time; t = time.time()\\n"
            "while time.time() - t < 0.4: pass\\ntime.sleep(5)']); time.sleep(5)")
    child = subprocess.Popen([sys.executable, "-c", code])
    try:
        time.sleep(1.0)
        u = resources.usage([child.pid])
        assert u["processes"] == 2, u
        assert u["rssMB"] > 30 and u["cpuS"] > 0.2, u
        assert resources.usage([999_999_999]) == {"processes": 0, "cpuS": 0.0, "rssMB": 0.0}
    finally:
        child.kill()
        child.wait()
    h = resources.host()
    assert h["cores"] >= 1 and h["memTotalMB"] > 0 and 0 < h["memAvailableMB"] <= h["memTotalMB"]


def test_service_reports_resources_in_describe():
    svc = SimulatorService(HostConfig(name="ref", driver="reference", slots=2))
    props = svc.info().properties
    res = json.loads(props["mlps.resources"])
    assert res["sessions"] == [] and res["host"]["cores"] >= 1 and "cpuS" in res["simhost"]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_hub_learns_cores_and_memory_per_session(tmp_path):
    readings = []

    def checker(endpoint, timeout):
        return {"properties": {"slots": "4", "sessions": "1", "mlps.resources": json.dumps(readings[-1])}}

    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": [{"name": "r", "level": "renode", "endpoint": "x:1"}],
                               "defaults": ["coarse", "detailed", "renode", "dramsys", "gem5",
                                            "renode_dramsys"]}), encoding="utf-8")
    hub = Hub(reg, checker=checker, clock=Clock())
    for i, (cpu, rss) in enumerate([(10.0, 400.0), (15.0, 420.0), (20.0, 380.0), (25.0, 390.0)]):
        readings.append({"host": {"t": 100.0 + 10 * i, "cores": 8}, "simhost": {},
                         "sessions": [{"slot": 0, "processes": 3, "cpuS": cpu, "rssMB": rss}]})
        hub.check_health()
    prof = hub.profiles["renode"]
    assert prof["samples"] == 3
    assert prof["coresPerSession"] == pytest.approx(0.5)          # 5 CPU seconds per 10 s
    assert 419.0 < prof["memMBPerSession"] <= 420.0                 # peak, decays slowly
    view = hub.resources()
    assert view["levels"]["renode"]["sessions"] == 1 and view["levels"]["renode"]["cores"] == pytest.approx(0.5)
    assert view["levels"]["renode"]["profile"]["samples"] == 3 and view["host"]["cores"] >= 1
    inst = hub.simulators()[0]
    assert "mlps.resources" not in inst["info"]["properties"] and inst["resources"]["sessions"][0]["cores"] == 0.5
    # a new session in the slot (CPU counter restarts lower) does not give a negative rate
    readings.append({"host": {"t": 150.0, "cores": 8}, "sessions": [{"slot": 0, "processes": 3, "cpuS": 1.0,
                                                                      "rssMB": 300.0}]})
    hub.check_health()
    assert hub.profiles["renode"]["samples"] == 3
    assert "resources" in hub.status()
    # X22 review: a new session with a higher counter is told apart by its root process
    readings.append({"host": {"t": 160.0, "cores": 8}, "sessions": [{"slot": 0, "processes": 3, "cpuS": 40.0,
                                                                      "rssMB": 300.0, "root": "77:123"}]})
    hub.check_health()
    assert hub.profiles["renode"]["samples"] == 3, "first reading of the new session"


def test_in_process_sessions_share_the_simhost(tmp_path):
    """The sessions of an in-process driver (sim-coarse) get an equal share of the sim host."""
    readings = []

    def checker(endpoint, timeout):
        return {"properties": {"mlps.resources": json.dumps(readings[-1])}}

    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": [{"name": "c", "level": "coarse", "endpoint": "x:1"}],
                               "defaults": ["coarse", "detailed", "renode", "dramsys", "gem5",
                                            "renode_dramsys"]}), encoding="utf-8")
    hub = Hub(reg, checker=checker, clock=Clock())
    idle = {"slot": None, "inProcess": True}
    for i, cpu in enumerate([4.0, 12.0, 20.0]):
        readings.append({"host": {"t": 10.0 * i, "cores": 8}, "simhost": {"cpuS": cpu, "rssMB": 80.0},
                         "sessions": [dict(idle, slot=0), dict(idle, slot=1)]})
        hub.check_health()
    prof = hub.profiles["coarse"]
    assert prof["samples"] == 2 and prof["inProcess"] is True
    assert prof["coresPerSession"] == pytest.approx(0.4)          # 8 CPU seconds per 10 s, two sessions
    assert prof["memMBPerSession"] == pytest.approx(40.0)
    sess = hub.simulators()[0]["resources"]["sessions"]
    assert [s["cores"] for s in sess] == [0.4, 0.4] and all(s["inProcess"] for s in sess)
    assert hub.resources()["levels"]["coarse"]["profile"]["inProcess"] is True


def test_bad_reports_and_changing_shares_do_not_disturb_the_hub(tmp_path):
    """X22 review: a malformed report is ignored (the dispatch goes on); a reading in which the number of
    in-process sessions changed is skipped; a session whose child has ended is left out."""
    readings = []

    def checker(endpoint, timeout):
        return {"properties": {"mlps.resources": readings[-1] if isinstance(readings[-1], str)
                               else json.dumps(readings[-1])}}

    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": [{"name": "c", "level": "coarse", "endpoint": "x:1", "slots": 1}],
                               "defaults": ["coarse", "detailed", "renode", "dramsys", "gem5",
                                            "renode_dramsys"]}), encoding="utf-8")
    hub = Hub(reg, checker=checker, clock=Clock())
    for bad in ({"host": {"t": 0}, "sessions": [{"slot": 0, "processes": 1, "cpuS": "n/a"}]},
                {"host": {"t": 0}, "sessions": None}, {"host": {"t": 0}, "sessions": [{"slot": [1], "processes": 1}]},
                "not json", {"host": {}}):
        readings.append(bad)
        hub.check_health()
    queued = hub.acquire("coarse", "r", {})
    assert queued.state == "granted", "the health check and the dispatch went on"
    shared = {"slot": None, "inProcess": True}
    for i, (n, cpu) in enumerate([(4, 0.0), (1, 40.0), (1, 41.0)]):
        readings.append({"host": {"t": 10.0 * i, "cores": 8}, "simhost": {"cpuS": cpu, "rssMB": 200.0},
                         "sessions": [dict(shared, slot=k) for k in range(n)]})
        hub.check_health()
    prof = hub.profiles["coarse"]
    assert prof["samples"] == 1 and prof["coresPeak"] == pytest.approx(0.1), prof
    readings.append({"host": {"t": 40.0, "cores": 8}, "simhost": {"cpuS": 42.0, "rssMB": 200.0},
                     "sessions": [{"slot": 0, "processes": 0, "cpuS": 0.0, "rssMB": 0.0}]})
    hub.check_health()
    assert hub.profiles["coarse"]["samples"] == 1, "a session without a live process is not measured"


@linux
def test_cpu_of_ended_children_stays_in_the_sum():
    """X22 review: the CPU of a grandchild that has ended counts in its parent (cutime), so the sum does not drop."""
    code = ("import subprocess, sys, time; "
            "subprocess.run([sys.executable, '-c', 'import time; t = time.time()\\n"
            "while time.time() - t < 0.4: pass']); time.sleep(5)")
    child = subprocess.Popen([sys.executable, "-c", code])
    try:
        deadline = time.time() + 8.0          # under load the grandchild needs longer for its 0.4 s
        u = resources.usage([child.pid])
        while not (u["processes"] == 1 and u["cpuS"] > 0.3) and time.time() < deadline:
            time.sleep(0.2)
            u = resources.usage([child.pid])
        assert u["processes"] == 1 and u["cpuS"] > 0.3, u
        assert u["root"].startswith(f"{child.pid}:")
    finally:
        child.kill()
        child.wait()


def test_in_process_sessions_are_marked_and_open_carries_no_report():
    from mlps.simulator.v1 import simulator_pb2 as pb

    svc = SimulatorService(HostConfig(name="ref", driver="reference", slots=2))

    class Ctx:
        def abort(self, code, msg):
            raise RuntimeError(msg)

    opened = svc.Open(pb.OpenRequest(processing_rate=1.0), Ctx())
    assert "mlps.resources" not in opened.info.properties
    svc._resources_cache = None
    res = json.loads(svc.info().properties["mlps.resources"])
    assert res["sessions"] == [{"slot": 0, "inProcess": True}]
    svc.close_all()


def test_cores_are_not_learned_while_the_host_is_saturated(tmp_path):
    """E54: under saturation a process uses what it gets, not what it needs (eight coarse runs on eight
    cores: the learned need fell to a third and the hub admitted more runs); memory is still learned."""
    readings, cpu = [], {"busyS": 0.0, "totalS": 0.0, "stealS": 0.0}

    def checker(endpoint, timeout):
        return {"properties": {"slots": "4", "sessions": "1", "mlps.resources": json.dumps(readings[-1])}}

    def host():
        return {"cores": 8, "memTotalMB": 16000.0, "memAvailableMB": 12000.0, "cpu": dict(cpu)}

    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": [{"name": "r", "level": "renode", "endpoint": "x:1"}],
                               "defaults": ["coarse", "detailed", "renode", "dramsys", "gem5",
                                            "renode_dramsys"]}), encoding="utf-8")
    hub = Hub(reg, checker=checker, clock=Clock(), host=host, saturation=True)

    def step(i, session_cpu, busy_share, rss=400.0):
        cpu["totalS"] += 80.0                       # 10 s on 8 cores
        cpu["busyS"] += 80.0 * busy_share
        cpu["stealS"] += 8.0 * busy_share
        readings.append({"host": {"t": 100.0 + 10 * i, "cores": 8}, "simhost": {},
                         "sessions": [{"slot": 0, "processes": 3, "cpuS": session_cpu, "rssMB": rss}]})
        hub.check_health()

    for i, c in enumerate([0.0, 10.0, 20.0, 30.0]):   # 1 core per session, host half busy
        step(i, c, 0.5)
    assert hub.profiles["renode"]["coresPerSession"] == pytest.approx(1.0)
    assert hub.resources()["host"]["cpuShare"]["saturated"] is False
    for i, c in enumerate([33.0, 36.0, 39.0], start=4):   # 0.3 cores per session, host saturated
        step(i, c, 0.97, rss=500.0)
    prof = hub.profiles["renode"]
    assert prof["coresPerSession"] == pytest.approx(1.0) and prof["coresPeak"] == pytest.approx(1.0)
    assert prof["memMBPerSession"] == pytest.approx(500.0), "memory is still learned"
    share = hub.resources()["host"]["cpuShare"]
    assert share["saturated"] is True and share["busy"] == pytest.approx(0.97) and share["steal"] == pytest.approx(0.097)
    step(7, 49.0, 0.5)                                      # spare CPU again: learned on
    assert hub.profiles["renode"]["coresPerSession"] == pytest.approx(1.0)
    step(8, 54.0, 0.5)
    assert hub.profiles["renode"]["coresPerSession"] == pytest.approx(0.95)


@linux
def test_cpu_times_of_the_host():
    t = resources.cpu_times()
    assert t is not None and 0 <= t["busyS"] <= t["totalS"] and t["stealS"] >= 0
    assert "cpu" in resources.host()
