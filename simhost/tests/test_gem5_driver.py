"""LR4 (E55): the gem5 oracle driver (sims/gem5/base/harness/mlps-driver.py) - working set and cache
statistics, without gem5 itself (the driver's pure functions)."""
from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

import pytest

DRIVER = Path(__file__).resolve().parents[2] / "sims" / "gem5" / "base" / "harness" / "mlps-driver.py"


def _load(monkeypatch, tmp_path, **env):
    for key in ("MLPS_GEM5_TEMPLATE", "MLPS_GEM5_UTIL", "MLPS_GEM5_WORKER", "MLPS_GEM5_WORKER_WS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MLPS_GEM5_UTIL", str(tmp_path))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # no __pycache__ beside the harness: it would count into the hash of the base image (E55 review)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec = importlib.util.spec_from_file_location("mlps_gem5_driver", DRIVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_template_name_and_working_set_command_line(monkeypatch, tmp_path):
    (tmp_path / "template-caches.ini").write_text("[root]\ncmd=/x/worker 1000 64\nexecutable=/x/worker\n")
    drv = _load(monkeypatch, tmp_path, MLPS_GEM5_TEMPLATE="template-caches.ini")
    assert drv.TEMPLATE == str(tmp_path / "template-caches.ini")
    plain, ws = tmp_path / "a.ini", tmp_path / "b.ini"
    drv.write_config(str(plain), 1350, 64)
    drv.write_config(str(ws), 1350, 64, 4096)
    assert f"cmd={tmp_path}/worker 1350 64\n" in plain.read_text()
    assert f"executable={tmp_path}/worker\n" in plain.read_text()
    assert f"cmd={tmp_path}/worker-ws 1350 64 4096\n" in ws.read_text()
    assert f"executable={tmp_path}/worker-ws\n" in ws.read_text()
    default = _load(monkeypatch, tmp_path)
    assert default.TEMPLATE == str(tmp_path / "template.ini")


def test_cache_statistics_of_a_batch(monkeypatch, tmp_path):
    drv = _load(monkeypatch, tmp_path)
    stats = drv.parse_stats_text(
        "---------- Begin Simulation Statistics ----------\n"
        "simInsts 13500 # Number of instructions simulated\n"
        "system.cpu.numCycles 90000 # cycles\n"
        "system.cpu.dcache.overallMissRate::total 0.0474 # miss rate\n"
        "system.l2cache.overallMisses::total 64 # misses\n"
        "system.l2cache.overallAccesses::total 80 # accesses\n"
        "hostSeconds 0.5 # wall clock, left out\n")
    assert "hostSeconds" not in stats
    drv.note_batch(stats, 1_000_000)
    line = drv.stats_line()
    values = dict(kv.split("=") for kv in line.split()[1:])
    assert float(values["batch.l1dMissRate"]) == pytest.approx(0.0474)
    assert float(values["batch.l2MissRate"]) == pytest.approx(0.8)
    assert float(values["batch.l2Mpki"]) == pytest.approx(1000 * 64 / 13500)
    assert float(values["total.l2Misses"]) == 64 and float(values["total.l2Mpki"]) == pytest.approx(1000 * 64 / 13500)
    # without caches (the default template): the cache values are NaN, the totals stay without them
    drv2 = _load(monkeypatch, tmp_path)
    drv2.note_batch({"simInsts": 1000.0, "system.cpu.numCycles": 5000.0}, 10)
    v2 = dict(kv.split("=") for kv in drv2.stats_line().split()[1:])
    assert v2["batch.l2Mpki"] == "NaN" and v2["batch.l2MissRate"] == "NaN" and v2["total.l2MissRate"] == "NaN"
    # E55 review: no "0 L2 misses" for a configuration without an L2
    assert v2["total.l2Misses"] == "NaN" and v2["total.l2Accesses"] == "NaN"
    assert math.isclose(float(v2["batch.ipc"]), 0.2)


def test_working_set_without_worker_ws_is_an_error(monkeypatch, tmp_path):
    """E55 review: a base image without worker-ws must not silently ignore the working set."""
    (tmp_path / "template.ini").write_text("cmd=x\nexecutable=x\n")
    drv = _load(monkeypatch, tmp_path)
    with pytest.raises(RuntimeError, match="worker-ws"):
        drv.simulate("/bin/true", 10, 64, 4096)
