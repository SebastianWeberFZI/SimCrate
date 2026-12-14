"""Bench of the services with the example client (simhost/examples/client_bench.py, E70): runs, medians,
table, checks; via the hub with --quick."""
from __future__ import annotations

import importlib.util
import json
import sys

from mlps_simhost.hub import DEFAULT_REGISTRY, Hub, serve as serve_hub
from mlps_simhost.server import HostConfig, serve as serve_simhost

from conftest import ROOT

_EX = ROOT / "simhost" / "examples"
sys.path.insert(0, str(_EX))
_SPEC = importlib.util.spec_from_file_location("client_bench", _EX / "client_bench.py")
client_bench = importlib.util.module_from_spec(_SPEC)
sys.modules["client_bench"] = client_bench
_SPEC.loader.exec_module(client_bench)
fmi_client = client_bench.fmi_client


def _reference_factory(level, stats):
    return fmi_client.reference_opener()


def test_bench_writes_runs_summary_and_table(tmp_path):
    log = []
    s = client_bench.bench(_reference_factory, tmp_path, ["coarse", "detailed"], 2, [10.0, 30.0], log=log.append)
    assert sorted(p.name for p in tmp_path.glob("*.json")) == sorted(
        [f"{lv}-u{u}-s{k}.json" for lv in ("coarse", "detailed") for u in (10, 30) for k in (1, 2)]
        + ["coarse-check.json", "detailed-check.json", "summary.json"])
    c = s["services"]["coarse"]
    assert c["runs"] == 4 and set(c["wallPerSimS"]) == {"10", "30"}
    assert c["check"]["check"] == "reference" and c["check"]["identical"] and c["check"]["instances"] == 2
    assert s["services"]["detailed"]["check"]["check"] == "repeat"
    assert s["errors"] == []
    table = (tmp_path / "table.md").read_text()
    assert table.count("\n") == 4 and "| coarse |" in table and "reference: identical" in table
    r = json.loads((tmp_path / "coarse-u30-s2.json").read_text())
    assert r["until"] == 30.0 and r["result"]["final_clock"] >= 30.0 * 0.5
    assert len(log) == 10


def test_a_failing_run_is_recorded_and_the_bench_goes_on(tmp_path):
    def factory(level, stats):
        if level == "gem5":
            def broken():
                raise fmi_client.DriverError("no slot")
            return broken
        return fmi_client.reference_opener()
    s = client_bench.bench(factory, tmp_path, ["gem5", "coarse"], 1, [10.0], log=lambda m: None)
    assert [e["level"] for e in s["errors"]] == ["gem5", "gem5"]
    assert s["services"]["gem5"]["runs"] == 0 and s["services"]["gem5"]["startupS"] is None
    assert s["services"]["coarse"]["runs"] == 1
    assert "| gem5 | -- |" in (tmp_path / "table.md").read_text()


def test_main_checks_its_arguments(tmp_path):
    assert client_bench.main(["--hub", "http://x", "--out", str(tmp_path), "nosuchlevel"]) == 2
    assert client_bench.main(["--hub", "http://x", "--out", str(tmp_path), "--seeds", "0", "coarse"]) == 2
    assert client_bench.main(["--hub", "http://x", "--out", str(tmp_path), "--until", "0", "coarse"]) == 2


def test_quick_via_the_hub(tmp_path):
    cfg = HostConfig(name="Ref", suggested_level="coarse", driver="reference", slots=1)
    sim, service, port = serve_simhost(cfg, "127.0.0.1:0")
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"simulators": [{"name": "coarse", "level": "coarse",
                                               "endpoint": f"127.0.0.1:{port}", "slots": 1}],
                               "defaults": [e["name"] for e in DEFAULT_REGISTRY]}), encoding="utf-8")
    hub = Hub(reg, checker=lambda ep, to: {"properties": {}})
    hub.check_health()
    server = serve_hub(hub, "127.0.0.1", 0)
    try:
        out = tmp_path / "out"
        rc = client_bench.main(["--hub", f"http://127.0.0.1:{server.server_address[1]}", "--out", str(out),
                                "--quick", "--wait", "20", "coarse"])
        assert rc == 0
        s = json.loads((out / "summary.json").read_text())
        assert s["parameters"]["seeds"] == 1 and s["parameters"]["until"] == [20.0]
        assert s["services"]["coarse"]["check"]["identical"]
        assert json.loads((out / "environment.json").read_text())["hub"].startswith("http://127.0.0.1")
    finally:
        server.shutdown()
        service.close_all()
        sim.stop(0)
