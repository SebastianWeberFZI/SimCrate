"""X22 (E53): admission by resources and scheduling by response ratio in the hub.

- slots mode: engine leases FIFO up to the orchestrator's run limit, level leases as before (E14),
- resources mode: a run is admitted when its engine plus its largest session fit into the memory
  and cores the host has left; its sessions are then reserved,
- waiting requests are ordered by (waiting time + expected duration) / expected duration, and the
  first one that does not fit holds its resources (no starvation of large runs),
- the start level needs a slot no admitted run waits for; pace and engine profile are learned.
"""
from __future__ import annotations

import json
import urllib.request

import pytest

from mlps_simhost.hub import DEFAULT_NEED, DEFAULT_NEEDS, ENGINE, PACE_COARSE, Hub, serve


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


ENTRIES = [{"name": "coarse", "level": "coarse", "endpoint": "x:1", "slots": 4, "cost": 1},
           {"name": "renode", "level": "renode", "endpoint": "x:2", "slots": 4, "cost": 21},
           {"name": "gem5", "level": "gem5", "endpoint": "x:3", "slots": 1, "cost": 46},
           {"name": "companion", "level": "companion", "endpoint": "x:4", "slots": 4, "resolves": ["functional"]}]


def make(tmp_path, mode="resources", mem=10_000.0, cores=8, margin=500.0, factor=1.0, entries=ENTRIES):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": entries, "defaults": [e["name"] for e in entries] + [
        "detailed", "dramsys", "renode_dramsys"]}), encoding="utf-8")
    host = {"cores": cores, "memTotalMB": mem, "memAvailableMB": mem}
    clock = Clock()
    hub = Hub(reg, checker=lambda ep, to: {"properties": {}}, clock=clock, admission=mode, mem_margin_mb=margin,
              cpu_factor=factor, host=lambda: dict(host))
    hub.check_health()
    return hub, clock, host


def engine(hub, run, levels, start=None, sim_end=20000.0, config=None, max_runs=None):
    body = {"levels": levels, "startLevel": start or levels[0], "simEnd": sim_end, "config": config or run}
    if max_runs is not None:
        body["max"] = max_runs
    return hub.acquire(ENGINE, run, body)


def test_slots_mode_admits_runs_fifo_up_to_the_limit(tmp_path):
    hub, _, _ = make(tmp_path, mode="slots")
    a = engine(hub, "a", ["renode"], max_runs=2)
    b = engine(hub, "b", ["renode"], max_runs=2)
    c = engine(hub, "c", ["coarse"], max_runs=2)
    assert (a.state, b.state, c.state) == ("granted", "granted", "queued")
    hub.release(a.id)
    assert c.state == "granted"
    s = hub.acquire("renode", "b", {})
    assert s.state == "granted" and s.instance == "renode"


def test_memory_decides_how_many_runs_compute(tmp_path):
    need = DEFAULT_NEEDS[ENGINE][0] + DEFAULT_NEEDS["renode"][0]          # per run
    hub, _, host = make(tmp_path, mem=need * 2 + 500.0 + 100.0)           # room for two runs and the margin
    runs = [engine(hub, f"r{i}", ["coarse", "renode"]) for i in range(3)]
    assert [r.state for r in runs] == ["granted", "granted", "queued"]
    assert runs[2].blocked == "memory (reserved)" and hub.reserved_id == runs[2].id
    # the sessions of admitted runs are reserved: they get their slots without a new check
    sessions = [hub.acquire("renode", f"r{i}", {}) for i in range(2)]
    assert all(s.state == "granted" for s in sessions)
    hub.release(sessions[0].id)
    hub.release(runs[0].id)
    assert runs[2].state == "granted"
    view = hub.admission_view()
    assert view["mode"] == "resources" and view["engines"]["running"] == 2
    assert view["needs"]["renode"] == {"memMB": DEFAULT_NEEDS["renode"][0], "cores": DEFAULT_NEEDS["renode"][1],
                                       "learned": False, "paceSPerSimS": round(21 * PACE_COARSE, 5)}


def test_measured_use_counts_against_the_reservation(tmp_path):
    """free = available + used by granted leases - reserved for them - margin"""
    hub, _, host = make(tmp_path, mem=6000.0)
    a = engine(hub, "a", ["renode"])
    assert a.state == "granted"
    free0 = hub._budget()[0]
    assert free0 == pytest.approx(6000.0 - DEFAULT_NEEDS[ENGINE][0] - DEFAULT_NEEDS["renode"][0] - 500.0)
    # the engine has grown (below its profile), the host has as much less: the free memory stays the same
    grown = DEFAULT_NEEDS[ENGINE][0] - 100.0
    hub.heartbeat(a.id, {"usage": {"cpuS": 1.0, "rssMB": grown}})
    host["memAvailableMB"] = 6000.0 - grown
    hub._host_cache = None
    assert hub._budget()[0] == pytest.approx(free0)
    # an engine above its profile raises its reservation
    hub.heartbeat(a.id, {"usage": {"cpuS": 2.0, "rssMB": DEFAULT_NEEDS[ENGINE][0] + 300.0}})
    assert hub._run_need(a)[0] == pytest.approx(DEFAULT_NEEDS[ENGINE][0] + 300.0 + DEFAULT_NEEDS["renode"][0])


def test_cores_are_checked_with_the_factor(tmp_path):
    hub, _, _ = make(tmp_path, cores=2)                               # 1.5 cores per run (engine 0.5 + renode 1)
    a, b = engine(hub, "a", ["renode"]), engine(hub, "b", ["renode"])
    assert (a.state, b.state, b.blocked) == ("granted", "queued", "cores (reserved)")
    (tmp_path / "x").mkdir()
    hub2, _, _ = make(tmp_path / "x", cores=2, factor=2.0)
    a2, b2 = engine(hub2, "a", ["renode"]), engine(hub2, "b", ["renode"])
    assert (a2.state, b2.state) == ("granted", "granted")


def test_the_first_run_is_always_admitted(tmp_path):
    hub, clock, _ = make(tmp_path, mem=1000.0)
    a = engine(hub, "a", ["gem5"])
    assert a.state == "queued", "right after a start of the hub, running runs re-register first"
    clock.t += hub.ttl
    hub.check_health()
    assert a.state == "granted", "with nothing running, a run that does not fit still starts"


def test_response_ratio_and_reservation_protect_a_large_run(tmp_path):
    big_need = DEFAULT_NEEDS[ENGINE][0] + DEFAULT_NEEDS["gem5"][0]
    small_need = DEFAULT_NEEDS[ENGINE][0] + DEFAULT_NEEDS["coarse"][0]
    hub, clock, _ = make(tmp_path, mem=small_need + big_need + 500.0 - 1.0, entries=[
        dict(e, slots=8) if e["level"] == "gem5" else e for e in ENTRIES])
    first = engine(hub, "first", ["coarse"])
    assert first.state == "granted"                                     # free now: big_need - 1
    clock.t += 100
    big = engine(hub, "big", ["gem5"])
    assert big.state == "queued" and big.blocked == "memory (reserved)"
    clock.t += 10
    small = engine(hub, "small", ["coarse"])
    # the small run would fit, but the large one waits longer relative to its duration and holds the room
    assert small.state == "queued" and small.blocked == "memory"
    assert hub._priority(big, clock.t) > 1.0 and hub._priority(small, clock.t) == pytest.approx(1.0)
    hub.release(first.id)
    assert big.state == "granted" and small.state == "queued"


def test_short_runs_overtake_by_response_ratio(tmp_path):
    one_run = DEFAULT_NEEDS[ENGINE][0] + DEFAULT_NEEDS["coarse"][0]
    hub, clock, _ = make(tmp_path, mem=one_run + 500.0 + 10.0)      # room for one run
    hold = engine(hub, "hold", ["coarse"])
    clock.t += 1
    first = engine(hub, "first", ["coarse"], sim_end=1_000_000.0)         # next in line: holds the room
    clock.t += 1
    long_run = engine(hub, "long", ["coarse"], sim_end=1_000_000.0)       # expected 3300 s
    clock.t += 50
    short = engine(hub, "short", ["coarse"], sim_end=1000.0)              # expected 3.3 s: ratio grows fast
    clock.t += 5
    assert hub.reserved_id == first.id
    order = sorted([long_run, short], key=lambda l: hub._order(l, clock.t))
    assert order[0] is short
    hub.release(hold.id)
    assert first.state == "granted", "the holder of the reservation is not overtaken"
    hub.release(first.id)
    assert short.state == "granted" and long_run.state == "queued", "then the response ratio decides"


def test_start_level_needs_a_slot_no_admitted_run_waits_for(tmp_path):
    hub, _, _ = make(tmp_path)
    a = engine(hub, "a", ["gem5"])
    b = engine(hub, "b", ["gem5"])
    assert (a.state, b.state, b.blocked) == ("granted", "queued", "slots")
    s = hub.acquire("gem5", "a", {})
    assert s.state == "granted" and b.state == "queued"
    hub.release(s.id)                                    # run a switches away from gem5
    assert b.state == "granted"


def test_functional_simulator_is_held_beside_the_timing_level(tmp_path):
    hub, _, _ = make(tmp_path)
    a = engine(hub, "a", ["companion", "coarse", "renode"], start="coarse")
    mem, cpu = hub._run_need(a)
    assert mem == pytest.approx(DEFAULT_NEEDS[ENGINE][0] + DEFAULT_NEED[0] + DEFAULT_NEEDS["renode"][0])
    assert cpu == pytest.approx(DEFAULT_NEEDS[ENGINE][1] + DEFAULT_NEED[1] + DEFAULT_NEEDS["renode"][1])
    # without levels: the largest level of the hub (conservative), no functional simulator
    b = engine(hub, "b", [], start="auto")
    largest = max(DEFAULT_NEEDS[l][0] for l in ("coarse", "renode", "gem5"))
    assert hub._run_need(b)[0] == pytest.approx(DEFAULT_NEEDS[ENGINE][0] + largest)


def test_pace_and_engine_profile_are_learned(tmp_path):
    hub, clock, _ = make(tmp_path)
    a = engine(hub, "a", ["renode"], config="fs-renode-only")
    s = hub.acquire("renode", "a", {"t": 0.0})
    for i in range(1, 6):
        clock.t += 10
        hub.heartbeat(s.id, {"t": 100.0 * i})
        hub.heartbeat(a.id, {"t": 100.0 * i, "usage": {"cpuS": 4.0 * i, "rssMB": 700.0}})
    hub.release(s.id)
    hub.release(a.id)
    assert hub.pace["renode"] == pytest.approx(50.0 / 500.0)            # 50 s wall for 500 s simulated
    assert hub.pace_config["fs-renode-only"] == pytest.approx(50.0 / 500.0)
    prof = hub.profiles[ENGINE]
    assert prof["coresPerSession"] == pytest.approx(0.4) and prof["memMBPerSession"] == pytest.approx(700.0)
    b = engine(hub, "b", ["renode"], config="fs-renode-only", sim_end=1000.0)
    assert hub._expected(b) == pytest.approx(100.0)


def test_composite_needs_its_parts_and_its_part_leases_are_covered(tmp_path):
    entries = ENTRIES + [{"name": "dramsys", "level": "dramsys", "endpoint": "x:5", "slots": 2},
                         {"name": "rd", "level": "renode_dramsys", "endpoint": "x:6", "slots": 1,
                          "parts": ["renode", "dramsys"]}]
    hub, _, _ = make(tmp_path, entries=entries)
    mem, _ = hub._need("renode_dramsys")
    assert mem == pytest.approx(sum(DEFAULT_NEEDS[l][0] for l in ("renode_dramsys", "renode", "dramsys")))
    part = hub.acquire("renode", "composite:renode_dramsys/0", {})
    assert hub._lease_need(part) == (0.0, 0.0) and part.state == "granted"


def test_http_engine_lease_and_status(tmp_path):
    hub, _, _ = make(tmp_path)
    http = serve(hub, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{http.server_address[1]}/api/v1/"
    try:
        req = urllib.request.Request(url + "leases", method="POST", data=json.dumps(
            {"level": "engine", "run": "r1", "levels": ["coarse"], "startLevel": "coarse", "simEnd": 100.0,
             "config": "fs-coarse-only", "max": 6}).encode(), headers={"Content-Type": "application/json"})
        lease = json.loads(urllib.request.urlopen(req).read())
        assert lease["state"] == "granted" and lease["kind"] == "engine" and lease["levels"] == ["coarse"]
        status = json.loads(urllib.request.urlopen(url + "status").read())
        adm = status["admission"]
        assert adm["mode"] == "resources" and adm["engineMax"] == 6 and adm["engines"]["running"] == 1
        assert adm["free"]["memMB"] == pytest.approx(10_000.0 - DEFAULT_NEEDS[ENGINE][0] - DEFAULT_NEEDS["coarse"][0]
                                                     - 500.0)
    finally:
        http.shutdown()


def test_a_large_run_is_not_starved_by_a_stream_of_small_ones(tmp_path):
    """X22 review: with the order re-sorted on every pass, short runs took the freed memory and a gem5 run
    waited about as long as its own expected duration. Now the first request that does not fit holds the
    room, and one that has waited max_wait_s goes first: the large run starts within that bound."""
    small_need = DEFAULT_NEEDS[ENGINE][0] + DEFAULT_NEEDS["coarse"][0]
    hub, clock, _ = make(tmp_path, mem=3 * small_need + 500.0 + 10.0, entries=[
        dict(e, slots=16) for e in ENTRIES])
    clock.t += hub.ttl
    running, n = [], 0
    big = None
    for step in range(400):                      # 10 s per step: small runs of 60 s arrive every 10 s
        clock.t += 10
        running = [(lease, end) for lease, end in running if not (end <= clock.t and hub.release(lease.id))]
        n += 1
        engine(hub, f"s{n}", ["coarse"], sim_end=20000.0)
        if step == 5:
            big = engine(hub, "big", ["gem5"], sim_end=150000.0)          # expected 150000 * 46 * 3.3 ms
        hub.check_health()
        for lease in list(hub.leases.values()):
            if lease.level == ENGINE and lease.state == "granted" and all(l is not lease for l, _ in running):
                running.append((lease, clock.t + (600.0 if lease is big else 60.0)))
        if big is not None and big.state == "granted":
            break
    assert big is not None and big.state == "granted"
    waited = big.granted - big.requested
    assert waited <= hub.max_wait_s + 120.0, waited


def test_stale_session_memory_is_not_counted_after_a_release(tmp_path):
    """X22 review: after a release the host already has the memory back while the last report still lists
    the session; the report of that instance is dropped until the next health check."""
    hub, _, host = make(tmp_path, mem=8000.0)
    hub.instances["renode"].resources = {"sessions": [{"slot": 0, "processes": 2, "rssMB": 900.0}]}
    s = hub.acquire("renode", "plain", {})                      # a run without admission: needs 1000 MB
    assert s.state == "granted"
    hub.release(s.id)
    assert hub.instances["renode"].resources is None
    assert hub._budget()[0] == pytest.approx(8000.0 - 500.0)


def test_running_runs_register_again_and_repeated_requests_get_the_same_lease(tmp_path):
    hub, clock, _ = make(tmp_path, mem=3000.0)
    a = hub.acquire(ENGINE, "a", {"levels": ["gem5"], "startLevel": "gem5", "running": True})
    assert a.state == "granted", "a computing run whose lease was lost is registered again at once"
    b = engine(hub, "b", ["gem5"])
    again = engine(hub, "b", ["gem5"])
    assert again is b and b.state == "queued", "a repeated request (after a timeout) gets the same lease"
    clock.t += hub.ttl
    hub.check_health()
    assert b.state == "queued", "the re-registered run counts: no progress rule"


def test_functional_slot_is_checked_at_admission(tmp_path):
    entries = [dict(e, slots=1) if e["level"] == "companion" else e for e in ENTRIES]
    hub, _, _ = make(tmp_path, entries=entries)
    a = hub.acquire(ENGINE, "a", {"levels": ["coarse"], "startLevel": "coarse", "functional": "companion"})
    b = hub.acquire(ENGINE, "b", {"levels": ["coarse"], "startLevel": "coarse", "functional": "companion"})
    assert (a.state, b.state, b.blocked) == ("granted", "queued", "slots")
    f = hub.acquire("companion", "a", {})                          # the functional simulator first
    assert f.state == "granted" and b.state == "queued", "the start level is still promised to run a"
    assert hub._run_need(a)[0] == pytest.approx(DEFAULT_NEEDS[ENGINE][0] + DEFAULT_NEEDS["coarse"][0] + DEFAULT_NEED[0])


def test_progress_rule_ignores_the_runs_own_leases(tmp_path):
    """X22 review: a run without admission that holds coarse and needs gem5 waited for ever."""
    hub, clock, _ = make(tmp_path, mem=1000.0)
    clock.t += hub.ttl
    own = hub.acquire("coarse", "plain", {})
    switch = hub.acquire("gem5", "plain", {})
    assert own.state == "granted" and switch.state == "granted"
