"""FMI 3 API (E17): FMI calls over gRPC = direct driver calls.

The test run is ProfileSession (the call sequence of FmuQueueingResourceAdapter)
- once directly on the driver, once via the FMI 3 API with a driver that
sends every call as an RPC. Both paths must be bit-identical.
"""
from __future__ import annotations

import queue
import struct

import grpc
import pytest

from mlps.fmi3.v1 import fmi3_pb2 as fb
from mlps.fmi3.v1 import fmi3_pb2_grpc as fb_grpc
from mlps.simulator.v1 import simulator_pb2 as pb
from mlps.simulator.v1 import simulator_pb2_grpc as pb_grpc
from mlps_simhost.drivers.base import DiscreteUpdate, Driver, DriverError, StepResult
from mlps_simhost.drivers.fmi3_ctypes import Fmi3CtypesDriver
from mlps_simhost.profile import ProfileSession
from mlps_simhost.server import HostConfig, serve

from conftest import COARSE_TOKEN
from test_coarse_equivalence import random_events


def _check(name: str, status: int, message: str = "") -> None:
    if status not in (0, 1):
        raise DriverError(f"{name}: fmi3Status={status} {message}", status)


class UnaryDriver(Driver):
    """Driver over the unary calls of the FMI 3 API."""

    kind = "fmi3-grpc"

    def __init__(self, channel: grpc.Channel) -> None:
        self.stub = fb_grpc.Fmi3CoSimulationStub(channel)
        self.iid = ""

    def _ref(self) -> fb.InstanceRef:
        return fb.InstanceRef(instance_id=self.iid)

    def instantiate(self, event_mode_used, env, *, instance_name=None, visible=None, logging_on=None,
                    early_return_allowed=None):
        r = self.stub.InstantiateCoSimulation(fb.InstantiateRequest(
            instance_name="MlpsQueueingRs", event_mode_used=event_mode_used, early_return_allowed=True,
            environment=dict(env)))
        _check("instantiate", r.status, r.message)
        self.iid = r.instance_id

    def enter_initialization_mode(self, start_time):
        r = self.stub.EnterInitializationMode(fb.EnterInitializationModeRequest(instance_id=self.iid,
                                                                                start_time=start_time))
        _check("enterInitializationMode", r.status, r.message)

    def exit_initialization_mode(self):
        r = self.stub.ExitInitializationMode(self._ref())
        _check("exitInitializationMode", r.status, r.message)

    def enter_event_mode(self):
        r = self.stub.EnterEventMode(self._ref())
        _check("enterEventMode", r.status, r.message)

    def enter_step_mode(self):
        r = self.stub.EnterStepMode(self._ref())
        _check("enterStepMode", r.status, r.message)

    def update_discrete_states(self):
        r = self.stub.UpdateDiscreteStates(self._ref())
        _check("updateDiscreteStates", r.status, r.message)
        return DiscreteUpdate(r.discrete_states_need_update, r.terminate_simulation, r.next_event_time_defined,
                              r.next_event_time)

    def do_step(self, current_time, step_size):
        r = self.stub.DoStep(fb.DoStepRequest(instance_id=self.iid, current_communication_point=current_time,
                                              communication_step_size=step_size))
        _check("doStep", r.status, r.message)
        return StepResult(r.event_handling_needed, r.terminate_simulation, r.early_return, r.last_successful_time)

    def get_float64(self, vr):
        r = self.stub.GetFloat64(fb.GetRequest(instance_id=self.iid, value_references=[vr]))
        _check("getFloat64", r.status, r.message)
        return r.values[0]

    def set_float64(self, vr, value):
        r = self.stub.SetFloat64(fb.SetFloat64Request(instance_id=self.iid, value_references=[vr], values=[value]))
        _check("setFloat64", r.status, r.message)

    def set_binary(self, vr, value):
        r = self.stub.SetBinary(fb.SetBinaryRequest(instance_id=self.iid, value_references=[vr], values=[value]))
        _check("setBinary", r.status, r.message)

    def set_clock(self, vr, active):
        r = self.stub.SetClock(fb.SetClockRequest(instance_id=self.iid, value_references=[vr], values=[active]))
        _check("setClock", r.status, r.message)

    def get_clock(self, vr):
        r = self.stub.GetClock(fb.GetRequest(instance_id=self.iid, value_references=[vr]))
        _check("getClock", r.status, r.message)
        return r.values[0]

    def get_state_text(self):
        r = self.stub.GetSerializedFMUState(self._ref())
        _check("getSerializedFMUState", r.status, r.message)
        return r.state.decode("ascii").strip().replace("\0", "")

    def set_state_text(self, text):
        r = self.stub.SetSerializedFMUState(fb.SetSerializedFMUStateRequest(
            instance_id=self.iid, state=(text + "\0").encode("ascii")))
        _check("setSerializedFMUState", r.status, r.message)

    def close(self):
        if self.iid:
            self.stub.Terminate(self._ref())
            self.stub.FreeInstance(self._ref())
            self.iid = ""


@pytest.fixture()
def coarse_host(coarse_library):
    cfg = HostConfig(name="MlpsQueueingRs", suggested_level="coarse", driver="fmi3", slots=2,
                     fmi3={"library": str(coarse_library), "model_identifier": "MlpsQueueingRs",
                           "instantiation_token": COARSE_TOKEN})
    server, service, port = serve(cfg, "127.0.0.1:0")
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    yield channel, service
    channel.close()
    service.close_all()
    server.stop(0)


def _trace(session, events):
    out = []
    for t, jobs in events:
        o = session.step(t, jobs)
        out.append(([(c.job_id, struct.pack("<d", c.time), c.queue_length) for c in o.completions],
                    [(s.job_id, s.queue_length) for s in o.submitted],
                    struct.pack("<d", o.clock), struct.pack("<d", o.next_event_time)))
    out.append(session.get_state())
    return out


@pytest.mark.parametrize("env", [{}, {"MLPS_COARSE_AGGREGATE": "1"}])
def test_fmi_ueber_grpc_bitgleich_zum_direkten_aufruf(coarse_host, coarse_library, env):
    channel, _ = coarse_host
    events = random_events(11, n=1500)
    direct = ProfileSession(Fmi3CtypesDriver(coarse_library, "MlpsQueueingRs", COARSE_TOKEN), 2)
    remote = ProfileSession(UnaryDriver(channel), 2)
    direct.open(1.0810638521955225, env)
    remote.open(1.0810638521955225, env)
    assert _trace(direct, events) == _trace(remote, events)
    # state there and back (switch): rest of the sequence equal again
    text = direct.get_state()
    direct.set_state(text)
    remote.set_state(text)
    tail = [(t + 10_000.0, jobs) for t, jobs in random_events(12, n=300)]
    assert _trace(direct, tail) == _trace(remote, tail)
    direct.close()
    remote.close()


def test_beschreibung_plaetze_und_status(coarse_host):
    channel, service = coarse_host
    stub = fb_grpc.Fmi3CoSimulationStub(channel)
    md = stub.GetModelDescription(fb.ModelDescriptionRequest())
    assert (md.model_identifier, md.mlps_profile, md.suggested_level) == ("MlpsQueueingRs", 2, "coarse")
    a = stub.InstantiateCoSimulation(fb.InstantiateRequest(instance_name="a", event_mode_used=True))
    b = stub.InstantiateCoSimulation(fb.InstantiateRequest(instance_name="b", event_mode_used=True))
    assert a.status == 0 and b.status == 0
    # slots shared with the Simulator API v1: both busy
    v1 = pb_grpc.ResourceSimulatorStub(channel)
    with pytest.raises(grpc.RpcError) as e:
        v1.Open(pb.OpenRequest(processing_rate=1.0))
    assert e.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
    assert stub.InstantiateCoSimulation(fb.InstantiateRequest(instance_name="c")).status == 4
    assert v1.Describe(pb.DescribeRequest()).properties["sessions"] == "2"
    # the FMU's fmi3Status passes through unchanged
    r = stub.SetSerializedFMUState(fb.SetSerializedFMUStateRequest(instance_id=a.instance_id, state=b"broken\0"))
    assert r.status == 3 and "fmi3DeserializeFMUState" in r.message
    # wrong calls: lengths do not match -> fmi3Error; unknown instance -> NOT_FOUND
    r = stub.SetFloat64(fb.SetFloat64Request(instance_id=a.instance_id, value_references=[7], values=[1.0, 2.0]))
    assert r.status == 3
    with pytest.raises(grpc.RpcError) as e:
        stub.GetFloat64(fb.GetRequest(instance_id="does-not-exist", value_references=[4]))
    assert e.value.code() == grpc.StatusCode.NOT_FOUND
    for x in (a, b):
        assert stub.FreeInstance(fb.InstanceRef(instance_id=x.instance_id)).status == 0
    assert stub.FreeInstance(fb.InstanceRef(instance_id=a.instance_id)).status == 3
    assert service._sessions == {}


def test_strom_mit_vorausgeschickten_aufrufen(coarse_host):
    """Session: calls without a return value go out without waiting; one Result per Call, in order."""
    channel, service = coarse_host
    stub = fb_grpc.Fmi3CoSimulationStub(channel)
    calls: queue.Queue = queue.Queue()
    responses = stub.Session(iter(calls.get, None))
    calls.put(fb.Call(instantiate=fb.InstantiateRequest(instance_name="MlpsQueueingRs", event_mode_used=True,
                                                        early_return_allowed=True)))
    assert next(responses).instance.status == 0
    descriptor = struct.pack("<dd", 0.0, 2.0)
    for c in (fb.Call(enter_initialization_mode=fb.EnterInitializationModeRequest(start_time=0.0)),
              fb.Call(exit_initialization_mode=fb.InstanceRef()),
              fb.Call(update_discrete_states=fb.InstanceRef()),
              fb.Call(enter_step_mode=fb.InstanceRef()),
              fb.Call(set_float64=fb.SetFloat64Request(value_references=[7], values=[1.0])),
              fb.Call(enter_event_mode=fb.InstanceRef()),
              fb.Call(set_binary=fb.SetBinaryRequest(value_references=[8], values=[descriptor])),
              fb.Call(set_clock=fb.SetClockRequest(value_references=[9], values=[True])),
              fb.Call(update_discrete_states=fb.InstanceRef()),
              fb.Call(enter_step_mode=fb.InstanceRef()),
              fb.Call(get_float64=fb.GetRequest(value_references=[4, 5]))):
        calls.put(c)
    results = [next(responses) for _ in range(11)]
    assert all(r.WhichOneof("result") in ("status", "update_discrete_states") for r in results[:10])
    assert results[-1].float64.values[0] == 1.0      # one job in the queue
    assert results[-1].float64.values[1] == 2.0      # completion at t = 2 (rate 1)
    calls.put(fb.Call(do_step=fb.DoStepRequest(current_communication_point=0.0, communication_step_size=5.0)))
    r = next(responses)
    step = r.do_step
    assert step.early_return and step.last_successful_time == 2.0
    assert 0 < r.service_seconds < 1.0               # E42: time in the FMU, reported with every answer
    calls.put(None)                                   # end of stream frees the instance
    assert list(responses) == []
    assert service._sessions == {}


def test_zustandsgroessen_ueber_die_fmi3_api(coarse_host):
    """E26: GetObservables (unary and in the stream), catalog in GetModelDescription."""
    channel, _ = coarse_host
    stub = fb_grpc.Fmi3CoSimulationStub(channel)
    md = stub.GetModelDescription(fb.ModelDescriptionRequest())
    assert md.properties["mlps.observables"] == "1"      # capability for the engine
    names = [s.name for s in md.observables]
    assert "busyTime" in names and "responseTimeMean" in names and len(names) == 19
    assert {s.name: s.kind for s in md.observables}["completed"] == "counter"
    session = ProfileSession(UnaryDriver(channel), 2)
    session.open(1.0, {})
    session.step(0.0, [(0, 2.0)])
    session.step(5.0)
    iid = session.driver.iid
    r = stub.GetObservables(fb.GetObservablesRequest(instance_id=iid, with_specs=True))
    assert r.status == 0 and len(r.specs) == 19
    assert r.values["completed"] == 1.0 and r.values["busyTime"] == 2.0 and r.values["elapsed"] == 5.0
    assert stub.GetObservables(fb.GetObservablesRequest(instance_id=iid)).specs == []
    session.close()
    # in the stream
    calls: queue.Queue = queue.Queue()
    responses = stub.Session(iter(calls.get, None))
    calls.put(fb.Call(instantiate=fb.InstantiateRequest(instance_name="MlpsQueueingRs", event_mode_used=True)))
    assert next(responses).instance.status == 0
    calls.put(fb.Call(get_observables=fb.GetObservablesRequest(with_specs=False)))
    res = next(responses)
    assert res.WhichOneof("result") == "observables" and res.observables.values["submitted"] == 0.0
    calls.put(fb.Call(free_instance=fb.InstanceRef()))
    assert next(responses).status.status == 0
    calls.put(None)


def test_observe_der_api_v1_liefert_alle_groessen(coarse_host):
    """E26: Observe of the Simulator API v1 carries the table; Describe names them."""
    channel, _ = coarse_host
    v1 = pb_grpc.ResourceSimulatorStub(channel)
    assert "busyTime" in v1.Describe(pb.DescribeRequest()).observables
    sid = v1.Open(pb.OpenRequest(processing_rate=1.0)).session_id
    v1.Step(pb.StepRequest(session_id=sid, advance_to=0.0, submit=[pb.Job(id=1, demand=3.0)]))
    v1.Step(pb.StepRequest(session_id=sid, advance_to=10.0))
    o = v1.Observe(pb.SessionRef(session_id=sid))
    assert o.values["serviceTimeLast"] == 3.0 and o.values["completed"] == 1.0
    v1.Close(pb.SessionRef(session_id=sid))
