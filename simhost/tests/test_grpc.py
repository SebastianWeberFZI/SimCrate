"""End to end over gRPC: service sim-coarse (C build) against a direct driver call."""
import math

import grpc

from conftest import COARSE_TOKEN
from mlps.simulator.v1 import simulator_pb2 as pb
from mlps.simulator.v1 import simulator_pb2_grpc as pb_grpc
from mlps_simhost.drivers.reference import ReferenceQueueingDriver
from mlps_simhost.profile import ProfileSession
from mlps_simhost.server import HostConfig, serve
from test_coarse_equivalence import random_events


def test_grpc_wie_direkt(coarse_library):
    cfg = HostConfig(name="MlpsQueueingRs", suggested_level="coarse", driver="fmi3",
                     fmi3={"library": str(coarse_library), "model_identifier": "MlpsQueueingRs",
                           "instantiation_token": COARSE_TOKEN})
    server, service, port = serve(cfg, "127.0.0.1:0")
    try:
        stub = pb_grpc.ResourceSimulatorStub(grpc.insecure_channel(f"127.0.0.1:{port}"))
        info = stub.Describe(pb.DescribeRequest())
        assert info.api_version == "mlps.simulator.v1" and info.suggested_level == "coarse"
        opened = stub.Open(pb.OpenRequest(processing_rate=1.0810638521955225,
                                          options={"MLPS_COARSE_AGGREGATE": "1"}))
        sid = opened.session_id
        assert math.isinf(opened.initial.next_event_time)

        ref = ProfileSession(ReferenceQueueingDriver(), 2)
        ref.open(1.0810638521955225, {"MLPS_COARSE_AGGREGATE": "1"})
        for t, jobs in random_events(11, n=1500):
            got = stub.Step(pb.StepRequest(session_id=sid, advance_to=t,
                                           submit=[pb.Job(id=i, demand=d) for i, d in jobs]))
            exp = ref.step(t, jobs)
            assert [(c.job_id, c.time, c.queue_length) for c in got.completions] == \
                   [(c.job_id, c.time, c.queue_length) for c in exp.completions]
            assert [(s.job_id, s.queue_length) for s in got.submitted] == \
                   [(s.job_id, s.queue_length) for s in exp.submitted]
            assert got.next_event_time == exp.next_event_time
            assert got.clock == exp.clock
        state = stub.GetState(pb.SessionRef(session_id=sid))
        assert state.text == ref.get_state()
        stub.Close(pb.SessionRef(session_id=sid))
    finally:
        service.close_all()
        server.stop(0)


def test_fehler_als_status(coarse_library):
    cfg = HostConfig(driver="reference")
    server, service, port = serve(cfg, "127.0.0.1:0")
    try:
        stub = pb_grpc.ResourceSimulatorStub(grpc.insecure_channel(f"127.0.0.1:{port}"))
        sid = stub.Open(pb.OpenRequest(processing_rate=1.0)).session_id
        stub.Step(pb.StepRequest(session_id=sid, advance_to=5.0))
        try:
            stub.Step(pb.StepRequest(session_id=sid, advance_to=1.0))
            raise AssertionError("a backward step must fail")
        except grpc.RpcError as e:
            assert e.code() == grpc.StatusCode.INVALID_ARGUMENT
        try:
            stub.Step(pb.StepRequest(session_id="doesnotexist", advance_to=1.0))
            raise AssertionError("an unknown session must fail")
        except grpc.RpcError as e:
            assert e.code() == grpc.StatusCode.NOT_FOUND
    finally:
        service.close_all()
        server.stop(0)
