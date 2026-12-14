"""E26: observables over the line protocol (OBS/OBSSPEC) and the gem5 driver."""
from __future__ import annotations

import importlib.util
import math
import sys
import textwrap
from pathlib import Path

import pytest

from mlps_simhost.drivers.base import ObservableSpec
from mlps_simhost.drivers.lineproto import LineProtocolDriver

ROOT = Path(__file__).resolve().parents[2]

KIND = textwrap.dedent('''
    import json, sys
    WITH_OBS = sys.argv[1] == "1"
    print("READY", flush=True)
    n = 0
    for line in sys.stdin:
        cmd = line.split()[0]
        if cmd == "TERM":
            print("OK", flush=True); break
        elif cmd == "OBS" and WITH_OBS:
            n += 1
            if n == 2:   # exception in the child on this request
                print("ERR", flush=True)
            else:
                print("OBS " + '{"busyTime": 1.5, "x.last": NaN, "nextTime": Infinity}', flush=True)
        elif cmd == "OBSSPEC" and WITH_OBS:
            print("OBSSPEC " + json.dumps([{"name": "busyTime", "unit": "s", "kind": "counter",
                                            "description": "b"}]), flush=True)
        elif cmd in ("INITMODE", "EXITINIT"):
            print("OK", flush=True)
        else:
            print("ERR", flush=True)
''')


@pytest.fixture()
def kind_script(tmp_path):
    p = tmp_path / "kind.py"
    p.write_text(KIND)
    return p


def test_kind_mit_obs(kind_script):
    d = LineProtocolDriver([sys.executable, str(kind_script), "1"])
    d.instantiate(False, {})
    try:
        o = d.observables()
        assert o["busyTime"] == 1.5 and math.isnan(o["x.last"]) and o["nextTime"] == math.inf
        assert d.observable_specs() == [ObservableSpec("busyTime", "s", "counter", "b")]
        # an ERR after successful requests applies to this request only
        assert d.observables() == {}
        assert d.observables()["busyTime"] == 1.5
    finally:
        d.close()


def test_kind_ohne_obs(kind_script):
    """A child without the extension answers ERR: no observables, the process keeps running."""
    d = LineProtocolDriver([sys.executable, str(kind_script), "0"])
    d.instantiate(False, {})
    try:
        assert d.observables() == {} and d.observable_specs() == []
        d.enter_initialization_mode(0.0)   # the child still answers
        assert d.observables() == {}       # not asked again
    finally:
        d.close()


def _gem5_driver():
    path = ROOT / "sims" / "gem5" / "base" / "harness" / "mlps-driver.py"
    spec = importlib.util.spec_from_file_location("mlps_gem5_driver", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


STATS = textwrap.dedent('''
    ---------- Begin Simulation Statistics ----------
    simSeconds                                   0.000001                       # old
    ---------- End Simulation Statistics   ----------

    ---------- Begin Simulation Statistics ----------
    simSeconds                                   0.000012                       # Number of seconds simulated (Second)
    simTicks                                     12000000                       # Number of ticks simulated (Tick)
    simInsts                                         4000                       # Number of instructions simulated (Count)
    simOps                                           4400                       # Number of ops (Count)
    hostSeconds                                      0.25                       # Real time elapsed on the host (Second)
    hostTickRate                                 48000000                       # (Tick/Second)
    system.cpu.numCycles                            12000                       # Number of cpu cycles simulated (Cycle)
    system.membus.transDist::ReadReq                  900                       # Transaction distribution (Count)
    system.cpu.statIssuedInstType_0::IntAlu          2500     62.50%     62.50% # Class of executed instruction. (Count)
    system.cpu.ipc                               0.333333                       # IPC (Count)
    system.cpu.something                              nan                       # (Count)
    ---------- End Simulation Statistics   ----------
''')


def test_gem5_statistik_letzter_block_ohne_host():
    drv = _gem5_driver()
    s = drv.parse_stats_text(STATS)
    assert s["simSeconds"] == 0.000012 and s["simInsts"] == 4000.0
    assert "hostSeconds" not in s and "hostTickRate" not in s
    assert s["system.membus.transDist::ReadReq"] == 900.0
    assert s["system.cpu.statIssuedInstType_0::IntAlu"] == 2500.0
    assert math.isnan(s["system.cpu.something"])


def test_gem5_stats_zeile_batch_und_summen():
    drv = _gem5_driver()
    drv.note_batch(drv.parse_stats_text(STATS), 12000000)
    drv.note_batch(drv.parse_stats_text(STATS), 12000000)
    line = drv.stats_line()
    assert line.startswith("STATS ")
    kv = dict(tok.split("=", 1) for tok in line.split()[1:])
    assert float(kv["batch.ipc"]) == pytest.approx(4000 / 12000)
    assert float(kv["batch.cpi"]) == 3.0
    assert float(kv["total.batches"]) == 2.0 and float(kv["total.insts"]) == 8000.0
    assert float(kv["stat.system.cpu.numCycles"]) == 12000.0
    assert kv["stat.system.cpu.something"] == "NaN"
    assert all("=" not in k for k in kv)
