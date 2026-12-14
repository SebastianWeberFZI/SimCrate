"""C build of MlpsQueueingRs (Linux) against the Python reference driver.

Same input sequence -> same outputs, bit for bit. This is the precondition
for the service sim-coarse to deliver the same numbers as the FMU in the
Eclipse prototype (same C source there, zig cc -O2).
"""
import math
import random
import struct

import pytest

from conftest import COARSE_TOKEN
from mlps_simhost.drivers.base import DriverError
from mlps_simhost.drivers.fmi3_ctypes import Fmi3CtypesDriver
from mlps_simhost.drivers.reference import ReferenceQueueingDriver
from mlps_simhost.profile import ProfileSession


def bits(x: float) -> bytes:
    return struct.pack("<d", x)


def run_trace(session, events):
    """events: list of (t, [(id, demand), ...]) - as the bridge sends them."""
    log = []
    for t, jobs in events:
        out = session.step(t, jobs)
        log.append((
            [(c.job_id, bits(c.time), c.queue_length) for c in out.completions],
            [(s.job_id, s.queue_length) for s in out.submitted],
            bits(out.clock), bits(out.next_event_time),
            bits(out.observables.queue_length), bits(out.observables.busy),
            # E26: all observables bit-identical (C against the Python reference)
            sorted((k, bits(v)) for k, v in session.driver.observables().items()),
        ))
    return log


def random_events(seed, n=3000, rate=0.4):
    rnd = random.Random(seed)
    t = 0.0
    events = []
    job = 0
    for _ in range(n):
        t += rnd.expovariate(rate)
        if rnd.random() < 0.6:
            events.append((t, [(job, rnd.lognormvariate(0.5, 0.8))]))
            job += 1
        else:
            events.append((t, []))  # wake-up without submission
    return events


def sessions(lib, profile, env):
    c = ProfileSession(Fmi3CtypesDriver(lib, "MlpsQueueingRs", COARSE_TOKEN), profile)
    r = ProfileSession(ReferenceQueueingDriver(), profile)
    c.open(1.0810638521955225, env)
    r.open(1.0810638521955225, env)
    return c, r


@pytest.mark.parametrize("profile", [1, 2])
@pytest.mark.parametrize("env", [{}, {"MLPS_COARSE_AGGREGATE": "1"}])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_trace_bitgleich(coarse_library, profile, env, seed):
    c, r = sessions(coarse_library, profile, env)
    try:
        events = random_events(seed)
        assert run_trace(c, events) == run_trace(r, events)
        assert c.get_state() == r.get_state()
    finally:
        c.close()
        r.close()


def test_zustand_rundreise(coarse_library):
    c, r = sessions(coarse_library, 2, {"MLPS_COARSE_AGGREGATE": "1"})
    try:
        events = random_events(7, n=800)
        run_trace(c, events[:400])
        run_trace(r, events[:400])
        state = c.get_state()
        assert state == r.get_state() and state.startswith("MLPSRS1 ")
        # new instances, inject the state, keep running
        c2, r2 = sessions(coarse_library, 2, {"MLPS_COARSE_AGGREGATE": "1"})
        c2.set_state(state)
        r2.set_state(state)
        assert run_trace(c2, events[400:]) == run_trace(r2, events[400:])
        c2.close(); r2.close()
    finally:
        c.close()
        r.close()


def test_soll_feld_wird_ueberlesen(coarse_library):
    """D90 format id:rest:soll: the target (soll) is skipped, on every job (E27, before: finding E5.2)."""
    last = "MLPSRS1 10 2 1:0.5 2:0.25:3"
    every = "MLPSRS1 10 2 1:0.5:2 2:0.25:3"
    bad = "MLPSRS1 10 2 1:0.5:x 2:0.25:3"
    for text, should_fail in ((last, False), (every, False), (bad, True)):
        c, r = sessions(coarse_library, 2, {})
        try:
            for s in (c, r):
                if should_fail:
                    with pytest.raises(DriverError):
                        s.set_state(text)
                else:
                    s.set_state(text)
            if not should_fail:
                assert c.get_state() == r.get_state() == "MLPSRS1 10 2 1:0.5 2:0.25"
        finally:
            c.close()
            r.close()


def test_ewma_bleibt_nach_injektion(coarse_library):
    """E27 (finding E5.1 fixed): after SetFMUState the EWMA aggregation stays
    on, with its running mean; C and reference driver agree. A fresh instance
    starts the mean with the first new demand."""
    env = {"MLPS_COARSE_AGGREGATE": "1"}
    c = ProfileSession(Fmi3CtypesDriver(coarse_library, "MlpsQueueingRs", COARSE_TOKEN), 2)
    r = ProfileSession(ReferenceQueueingDriver(), 2)
    c.open(1.0, env)                            # rate 1: service time = demand
    r.open(1.0, env)
    try:
        for s in (c, r):
            s.step(0.0, [(0, 10.0)])            # EWMA starts at 10
            s.step(100.0)                        # job 0 done
            s.step(100.0, [(1, 2.0)])           # 0.1*2 + 0.9*10 = 9.2
            assert s.step(200.0).completions[0].time == 100.0 + 9.2
            s.set_state(s.get_state())          # the same instance after state injection
            s.step(200.0, [(2, 2.0)])           # EWMA 0.1*2 + 0.9*9.2
            assert s.step(300.0).completions[0].time == 200.0 + (0.1 * 2.0 + 0.9 * (0.1 * 2.0 + 0.9 * 10.0))
        assert c.get_state() == r.get_state()
    finally:
        c.close()
        r.close()
    # fresh instance with injected state: open jobs with their remaining time, new ones with EWMA from the first
    c, r = sessions(coarse_library, 2, env)
    try:
        for s in (c, r):
            s.set_state("MLPSRS1 50 1 7:3.0:5.0")
            s.step(50.0, [(8, 4.0)])            # EWMA starts at 4
            s.step(51.0, [(9, 1.0)])            # 0.1*1 + 0.9*4 = 3.7
        assert c.get_state() == r.get_state()
    finally:
        c.close()
        r.close()


def test_zustandsgroessen_katalog(coarse_library):
    """E26: modelDescription.xml and the reference driver know the same observables."""
    c, r = sessions(coarse_library, 2, {})
    try:
        assert c.driver.observable_specs() == r.driver.observable_specs()
        names = [s.name for s in c.driver.observable_specs()]
        assert len(names) == 19 and len(set(names)) == 19
        assert set(c.driver.observables()) == set(names)
    finally:
        c.close()
        r.close()


def test_zustandsgroessen_werte(coarse_library):
    """E26: counters and means agree with a hand calculation."""
    c, _ = sessions(coarse_library, 2, {})
    try:
        c.step(0.0, [(0, 1.0810638521955225 * 2.0)])     # service time 2 s
        c.step(1.0, [(1, 1.0810638521955225 * 1.0)])     # service time 1 s, shared from t=1
        c.step(10.0)
        o = c.driver.observables()
        assert o["submitted"] == 2.0 and o["completed"] == 2.0
        assert o["busyTime"] == 3.0 and o["elapsed"] == 10.0
        assert o["utilizationMean"] == 0.3
        assert o["serviceTimeMax"] == 2.0 and o["serviceTimeLast"] == 1.0
        # PS: job 0 has 1 s left at t=1, both share -> both done at t=3
        assert o["responseTimeMax"] == 3.0 and o["responseTimeLast"] == 2.0
        assert o["remainingWork"] == 0.0
        assert math.isnan(o["ewmaDemand"])
    finally:
        c.close()


def test_zustandsgroessen_ueberstehen_injektion(coarse_library):
    """E26: the observation belongs to the instance; taken-over jobs do not count as own response time."""
    c, r = sessions(coarse_library, 2, {})
    try:
        for s in (c, r):
            s.set_state("MLPSRS1 100 2 7:1.5 8:0.5")
        o = c.driver.observables()
        assert o["elapsed"] == 0.0 and o["submitted"] == 0.0
        for s in (c, r):
            s.step(110.0)
        oc, orf = c.driver.observables(), r.driver.observables()
        assert {k: bits(v) for k, v in oc.items()} == {k: bits(v) for k, v in orf.items()}
        assert oc["completed"] == 2.0 and math.isnan(oc["responseTimeMean"])
        assert oc["elapsed"] == 10.0
    finally:
        c.close()
        r.close()
