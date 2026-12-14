"""Driver for a simulator of another Sim-Host, over its MLPS FMI 3 API (E17; X21, E51).

Every driver call is one call on the ``Session`` stream of ``mlps.fmi3.v1.Fmi3CoSimulation``, as
the engine does it; the remote service maps it 1:1 to its own driver. When the stream ends (the
driver is closed, or its process is gone) the service frees the instance and its slot. The
composite simulator (``composite.py``) uses this driver for its parts, so that every part keeps
running in its own service with its own slots.
"""
from __future__ import annotations

import queue
import threading
from typing import Mapping

import grpc

from mlps.fmi3.v1 import fmi3_pb2 as fb
from mlps.fmi3.v1 import fmi3_pb2_grpc as fb_grpc

from .base import DiscreteUpdate, Driver, DriverError, ObservableSpec, StepResult

#: the property a service sets when it knows GetObservables (E26, fmi3_service.py)
OBSERVABLES_PROPERTY = "mlps.observables"
_END = object()


class RemoteFmi3Driver(Driver):
    """One instance in a remote Sim-Host (FMI 3 API, Session stream)."""

    kind = "fmi3-grpc"

    def __init__(self, endpoint: str, timeout_s: float = 600.0) -> None:
        self.endpoint = endpoint
        self.timeout_s = timeout_s
        self.channel = grpc.insecure_channel(endpoint)
        self.stub = fb_grpc.Fmi3CoSimulationStub(self.channel)
        self._description: fb.ModelDescription | None = None
        self._requests: queue.Queue = queue.Queue()
        self._results = None
        self._lock = threading.Lock()
        self._open = False

    # -- transport -------------------------------------------------------------

    def description(self) -> fb.ModelDescription:
        if self._description is None:
            try:
                self._description = self.stub.GetModelDescription(fb.ModelDescriptionRequest(),
                                                                  timeout=self.timeout_s)
            except grpc.RpcError as e:
                raise DriverError(f"{self.endpoint} getModelDescription: {e.code().name} {e.details()}") from None
        return self._description

    def _iter(self):
        while True:
            item = self._requests.get()
            if item is _END:
                return
            yield item

    def _call(self, name: str, **call) -> fb.Result:
        with self._lock:
            if self._results is None:
                self._results = self.stub.Session(self._iter())
            self._requests.put(fb.Call(**call))
            try:
                return next(self._results)
            except StopIteration:
                raise DriverError(f"{self.endpoint} {name}: the session stream ended") from None
            except grpc.RpcError as e:
                raise DriverError(f"{self.endpoint} {name}: {e.code().name} {e.details()}") from None

    def _status(self, name: str, **call) -> None:
        s = self._call(name, **call).status
        if s.status not in (0, 1):
            raise DriverError(f"{self.endpoint} {name}: fmi3Status={s.status} {s.message}".rstrip(), s.status)

    @staticmethod
    def _check(endpoint: str, name: str, status: int, message: str) -> None:
        if status not in (0, 1):
            raise DriverError(f"{endpoint} {name}: fmi3Status={status} {message}".rstrip(), status)

    # -- Driver ------------------------------------------------------------------

    def instantiate(self, event_mode_used: bool, env: Mapping[str, str], *, instance_name: str | None = None,
                    visible: bool | None = None, logging_on: bool | None = None,
                    early_return_allowed: bool | None = None) -> None:
        name = instance_name or self.description().model_identifier
        r = self._call("instantiate", instantiate=fb.InstantiateRequest(
            instance_name=name, visible=bool(visible), logging_on=bool(logging_on), event_mode_used=event_mode_used,
            early_return_allowed=True if early_return_allowed is None else early_return_allowed,
            environment=dict(env))).instance
        self._check(self.endpoint, "instantiate", r.status, r.message)
        self._open = True

    def enter_initialization_mode(self, start_time: float) -> None:
        self._status("enterInitializationMode",
                     enter_initialization_mode=fb.EnterInitializationModeRequest(start_time=start_time))

    def exit_initialization_mode(self) -> None:
        self._status("exitInitializationMode", exit_initialization_mode=fb.InstanceRef())

    def enter_event_mode(self) -> None:
        self._status("enterEventMode", enter_event_mode=fb.InstanceRef())

    def enter_step_mode(self) -> None:
        self._status("enterStepMode", enter_step_mode=fb.InstanceRef())

    def update_discrete_states(self) -> DiscreteUpdate:
        r = self._call("updateDiscreteStates", update_discrete_states=fb.InstanceRef()).update_discrete_states
        self._check(self.endpoint, "updateDiscreteStates", r.status, r.message)
        return DiscreteUpdate(r.discrete_states_need_update, r.terminate_simulation, r.next_event_time_defined,
                              r.next_event_time)

    def do_step(self, current_time: float, step_size: float) -> StepResult:
        r = self._call("doStep", do_step=fb.DoStepRequest(current_communication_point=current_time,
                                                          communication_step_size=step_size)).do_step
        self._check(self.endpoint, "doStep", r.status, r.message)
        return StepResult(r.event_handling_needed, r.terminate_simulation, r.early_return, r.last_successful_time)

    def get_float64(self, vr: int) -> float:
        r = self._call("getFloat64", get_float64=fb.GetRequest(value_references=[vr])).float64
        self._check(self.endpoint, "getFloat64", r.status, r.message)
        return r.values[0]

    def set_float64(self, vr: int, value: float) -> None:
        self._status("setFloat64", set_float64=fb.SetFloat64Request(value_references=[vr], values=[value]))

    def set_binary(self, vr: int, value: bytes) -> None:
        self._status("setBinary", set_binary=fb.SetBinaryRequest(value_references=[vr], values=[value]))

    def set_clock(self, vr: int, active: bool) -> None:
        self._status("setClock", set_clock=fb.SetClockRequest(value_references=[vr], values=[active]))

    def get_clock(self, vr: int) -> bool:
        r = self._call("getClock", get_clock=fb.GetRequest(value_references=[vr])).clock
        self._check(self.endpoint, "getClock", r.status, r.message)
        return r.values[0]

    def get_serialized_state(self) -> bytes:
        r = self._call("getSerializedFMUState", get_serialized_fmu_state=fb.InstanceRef()).serialized_fmu_state
        self._check(self.endpoint, "getSerializedFMUState", r.status, r.message)
        return bytes(r.state)

    def set_serialized_state(self, data: bytes) -> None:
        self._status("setSerializedFMUState", set_serialized_fmu_state=fb.SetSerializedFMUStateRequest(state=data))

    def get_state_text(self) -> str:
        return self.get_serialized_state().decode("ascii").strip().replace("\0", "")

    def set_state_text(self, text: str) -> None:
        self.set_serialized_state((text + "\0").encode("ascii"))

    def _observables(self, with_specs: bool) -> fb.ObservableValues | None:
        if not self._open or self.description().properties.get(OBSERVABLES_PROPERTY) != "1":
            return None
        r = self._call("getObservables", get_observables=fb.GetObservablesRequest(with_specs=with_specs)).observables
        self._check(self.endpoint, "getObservables", r.status, r.message)
        return r

    def observables(self) -> dict[str, float]:
        r = self._observables(False)
        return dict(r.values) if r is not None else {}

    def observable_specs(self) -> list[ObservableSpec]:
        r = self._observables(True)
        specs = list(r.specs) if r is not None and r.specs else list(self.description().observables)
        return [ObservableSpec(s.name, s.unit, s.kind or "gauge", s.description) for s in specs]

    def terminate(self) -> None:
        if self._open:
            self._status("terminate", terminate=fb.InstanceRef())

    def close(self) -> None:
        """Terminate, FreeInstance, end the stream (the service frees the slot in any case)."""
        try:
            if self._open:
                try:
                    self._call("terminate", terminate=fb.InstanceRef())
                finally:
                    self._call("freeInstance", free_instance=fb.InstanceRef())
        except DriverError:
            pass
        finally:
            self._open = False
            self._requests.put(_END)
            self.channel.close()
