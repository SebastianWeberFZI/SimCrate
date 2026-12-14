"""Smoke test of a running simulator service (``mlps-simhost --probe``).

Waits for the service, checks Describe, opens a session, submits three
jobs, advances and expects three completions. Also runs in the container:
``podman compose exec sim-coarse mlps-simhost --probe localhost:50051``.
"""
from __future__ import annotations

import math

import grpc

from mlps.simulator.v1 import simulator_pb2 as pb
from mlps.simulator.v1 import simulator_pb2_grpc as pb_grpc


def probe(target: str, level: str = "", timeout: float = 30.0) -> int:
    channel = grpc.insecure_channel(target)
    try:
        grpc.channel_ready_future(channel).result(timeout=timeout)
    except grpc.FutureTimeoutError:
        print(f"FAIL: {target} not reachable after {timeout:.0f} s")
        return 1
    stub = pb_grpc.ResourceSimulatorStub(channel)
    info = stub.Describe(pb.DescribeRequest())
    print(f"Describe: {info.name} level={info.suggested_level} api={info.api_version} driver={info.driver}")
    if level and info.suggested_level != level:
        print(f"FAIL: expected level {level}")
        return 1
    sid = stub.Open(pb.OpenRequest(processing_rate=1.0)).session_id
    stub.Step(pb.StepRequest(session_id=sid, advance_to=0.0,
                             submit=[pb.Job(id=i, demand=1.0 + i) for i in range(3)]))
    out = stub.Step(pb.StepRequest(session_id=sid, advance_to=100.0))
    done = [(c.job_id, round(c.time, 9)) for c in out.completions]
    print(f"Completions: {done}, next={out.next_event_time}")
    state = stub.GetState(pb.SessionRef(session_id=sid)).text
    print(f"State: {state}")
    stub.Close(pb.SessionRef(session_id=sid))
    channel.close()
    ok = len(done) == 3 and math.isinf(out.next_event_time)
    print("OK" if ok else "FAIL")
    return 0 if ok else 1
