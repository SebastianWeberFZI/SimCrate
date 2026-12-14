"""MLPS FMI 3 API (E17): FMI 3.0 co-simulation over gRPC.

Every call goes unchanged to the driver (``drivers.base.Driver``), which maps
exactly the fmi3 subset of the MLPS profile: fmi3_ctypes calls the FMU,
lineproto speaks the same lines with the Java child as the C shim
MlpsLauncher. The MLPS logic (which call when) lies with the client - in the
engine this is the unchanged ``FmuQueueingResourceAdapter`` of the Eclipse
prototype.

The service shares its slots with the Simulator API v1 (``SimulatorService``):
an FMI instance occupies a slot like a session.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Iterator

import grpc

from mlps.fmi3.v1 import fmi3_pb2 as fb
from mlps.fmi3.v1 import fmi3_pb2_grpc as fb_grpc

from .drivers.base import Driver, DriverError

LOG = logging.getLogger("mlps_simhost.fmi3")

OK, WARNING, DISCARD, ERROR, FATAL = 0, 1, 2, 3, 4
#: E26: property in GetModelDescription - the service knows GetObservables. A
#: service without it (state before E26) does not get the call (it would end the stream).
OBSERVABLES_PROPERTY = "mlps.observables"


class FmiInstance:
    """A driver instance with its slot; ``close()`` = Terminate + FreeInstance."""

    def __init__(self, driver: Driver, slot: int) -> None:
        self.driver = driver
        self.slot = slot
        self.freed = False

    def close(self) -> None:
        if not self.freed:
            self.freed = True
            self.driver.close()


def _spec(s) -> fb.ObservableSpec:
    return fb.ObservableSpec(name=s.name, unit=s.unit, kind=s.kind, description=s.description)


def add_to_server(service: "Fmi3Service", server: grpc.Server) -> None:
    fb_grpc.add_Fmi3CoSimulationServicer_to_server(service, server)


class Fmi3Service(fb_grpc.Fmi3CoSimulationServicer):

    def __init__(self, host: Any) -> None:
        # host: SimulatorService (slots, drivers, configuration)
        self.host = host
        self.calls: dict[str, Callable[[FmiInstance, Any], Any]] = {
            "enter_initialization_mode": self._enter_initialization_mode,
            "exit_initialization_mode": lambda i, m: self._status(i.driver.exit_initialization_mode),
            "enter_event_mode": lambda i, m: self._status(i.driver.enter_event_mode),
            "enter_step_mode": lambda i, m: self._status(i.driver.enter_step_mode),
            "update_discrete_states": self._update_discrete_states,
            "do_step": self._do_step,
            "get_float64": self._get_float64,
            "set_float64": lambda i, m: self._status(
                lambda: [i.driver.set_float64(vr, v) for vr, v in zip(m.value_references, m.values, strict=True)]),
            "set_binary": lambda i, m: self._status(
                lambda: [i.driver.set_binary(vr, v) for vr, v in zip(m.value_references, m.values, strict=True)]),
            "set_clock": lambda i, m: self._status(
                lambda: [i.driver.set_clock(vr, v) for vr, v in zip(m.value_references, m.values, strict=True)]),
            "get_clock": self._get_clock,
            "get_serialized_fmu_state": self._get_serialized_state,
            "set_serialized_fmu_state": lambda i, m: self._status(lambda: i.driver.set_serialized_state(m.state)),
            "terminate": lambda i, m: self._status(i.driver.terminate),
            "get_observables": self._get_observables,
        }

    # -- Description and instances -----------------------------------------

    def GetModelDescription(self, request, context):
        c = self.host.config
        props = {str(k): str(v) for k, v in c.properties.items()}
        # E26: capability GetObservables; the engine only asks services that report it
        props[OBSERVABLES_PROPERTY] = "1"
        return fb.ModelDescription(
            model_identifier=str(c.fmi3.get("model_identifier", c.name)),
            instantiation_token=str(c.fmi3.get("instantiation_token", "")),
            mlps_profile=int(c.profile), suggested_level=c.suggested_level, driver=c.driver, properties=props,
            observables=[_spec(s) for s in self.host.known_specs()])

    def _instantiate(self, m) -> tuple[fb.Instance, str | None, FmiInstance | None]:
        reserved = self.host.reserve()
        if reserved is None:
            return fb.Instance(status=FATAL, message=self.host.full_message()), None, None
        sid, slot = reserved
        env = self.host.environment(m.environment)
        try:
            driver = self.host.new_driver(slot)
            driver.instantiate(m.event_mode_used, env, instance_name=m.instance_name or None,
                               visible=m.visible, logging_on=m.logging_on,
                               early_return_allowed=m.early_return_allowed)
        except (DriverError, OSError, ValueError) as e:
            self.host.abort(sid)
            return fb.Instance(status=getattr(e, "status", ERROR), message=str(e)), None, None
        inst = FmiInstance(driver, slot)
        self.host.commit(sid, inst)
        LOG.info("FMI instance %s created (slot %d, eventModeUsed=%s, environment=%s)",
                 sid, slot, m.event_mode_used, sorted(env))
        return fb.Instance(instance_id=sid, status=OK), sid, inst

    def _free(self, sid: str) -> fb.Status:
        entry = self.host.release(sid)
        if entry is None:
            return fb.Status(status=ERROR, message=f"Unknown instance {sid}")
        inst, lock = entry
        with lock:
            try:
                inst.close()
            except DriverError as e:
                return fb.Status(status=e.status, message=str(e))
        LOG.info("FMI instance %s freed", sid)
        return fb.Status(status=OK)

    # -- Calls -----------------------------------------------------------------

    @staticmethod
    def _fail(e: Exception) -> tuple[int, str]:
        return (e.status if isinstance(e, DriverError) else ERROR), str(e)

    def _status(self, fn: Callable[[], Any]) -> fb.Status:
        try:
            fn()
            return fb.Status(status=OK)
        except (DriverError, ValueError) as e:
            st, msg = self._fail(e)
            return fb.Status(status=st, message=msg)

    def _enter_initialization_mode(self, i: FmiInstance, m) -> fb.Status:
        return self._status(lambda: i.driver.enter_initialization_mode(m.start_time))

    def _update_discrete_states(self, i: FmiInstance, m) -> fb.UpdateDiscreteStatesResult:
        try:
            u = i.driver.update_discrete_states()
        except (DriverError, ValueError) as e:
            st, msg = self._fail(e)
            return fb.UpdateDiscreteStatesResult(status=st, message=msg)
        return fb.UpdateDiscreteStatesResult(status=OK, discrete_states_need_update=u.need_update,
                                             terminate_simulation=u.terminate,
                                             next_event_time_defined=u.next_event_time_defined,
                                             next_event_time=u.next_event_time)

    def _do_step(self, i: FmiInstance, m) -> fb.DoStepResult:
        try:
            r = i.driver.do_step(m.current_communication_point, m.communication_step_size)
        except (DriverError, ValueError) as e:
            st, msg = self._fail(e)
            return fb.DoStepResult(status=st, message=msg)
        return fb.DoStepResult(status=OK, event_handling_needed=r.event_handling_needed,
                               terminate_simulation=r.terminate_requested, early_return=r.early_return,
                               last_successful_time=r.last_successful_time)

    def _get_float64(self, i: FmiInstance, m) -> fb.Float64Values:
        try:
            return fb.Float64Values(status=OK, values=[i.driver.get_float64(vr) for vr in m.value_references])
        except (DriverError, ValueError) as e:
            st, msg = self._fail(e)
            return fb.Float64Values(status=st, message=msg)

    def _get_clock(self, i: FmiInstance, m) -> fb.ClockValues:
        try:
            return fb.ClockValues(status=OK, values=[i.driver.get_clock(vr) for vr in m.value_references])
        except (DriverError, ValueError) as e:
            st, msg = self._fail(e)
            return fb.ClockValues(status=st, message=msg)

    def _get_observables(self, i: FmiInstance, m) -> fb.ObservableValues:
        """E26: all observables of the instance; specifications on request."""
        try:
            values = i.driver.observables()
            specs = i.driver.observable_specs() if m.with_specs else []
        except (DriverError, ValueError) as e:
            st, msg = self._fail(e)
            return fb.ObservableValues(status=st, message=msg)
        if m.with_specs and specs:
            self.host.remember_specs(specs)
        return fb.ObservableValues(status=OK, values=values, specs=[_spec(s) for s in specs])

    def _get_serialized_state(self, i: FmiInstance, m) -> fb.SerializedFMUState:
        try:
            return fb.SerializedFMUState(status=OK, state=i.driver.get_serialized_state())
        except (DriverError, ValueError) as e:
            st, msg = self._fail(e)
            return fb.SerializedFMUState(status=st, message=msg)

    def _instance(self, sid: str, context) -> tuple[FmiInstance, threading.Lock]:
        entry = self.host._sessions.get(sid)
        if entry is None or not isinstance(entry[0], FmiInstance):
            context.abort(grpc.StatusCode.NOT_FOUND, f"Unknown FMI instance {sid}")
        return entry

    def _unary(self, kind: str, m, context):
        inst, lock = self._instance(m.instance_id, context)
        with lock:
            return self.calls[kind](inst, m)

    # Unary - one call per fmi3 function
    def InstantiateCoSimulation(self, request, context):
        return self._instantiate(request)[0]

    def EnterInitializationMode(self, request, context):
        return self._unary("enter_initialization_mode", request, context)

    def ExitInitializationMode(self, request, context):
        return self._unary("exit_initialization_mode", request, context)

    def EnterEventMode(self, request, context):
        return self._unary("enter_event_mode", request, context)

    def EnterStepMode(self, request, context):
        return self._unary("enter_step_mode", request, context)

    def UpdateDiscreteStates(self, request, context):
        return self._unary("update_discrete_states", request, context)

    def DoStep(self, request, context):
        return self._unary("do_step", request, context)

    def GetFloat64(self, request, context):
        return self._unary("get_float64", request, context)

    def SetFloat64(self, request, context):
        return self._unary("set_float64", request, context)

    def SetBinary(self, request, context):
        return self._unary("set_binary", request, context)

    def SetClock(self, request, context):
        return self._unary("set_clock", request, context)

    def GetClock(self, request, context):
        return self._unary("get_clock", request, context)

    def GetSerializedFMUState(self, request, context):
        return self._unary("get_serialized_fmu_state", request, context)

    def SetSerializedFMUState(self, request, context):
        return self._unary("set_serialized_fmu_state", request, context)

    def Terminate(self, request, context):
        return self._unary("terminate", request, context)

    def FreeInstance(self, request, context):
        return self._free(request.instance_id)

    def GetObservables(self, request, context):
        return self._unary("get_observables", request, context)

    # Stream - the same calls in order, one Result per Call
    _RESULT_FIELD = {
        fb.Status: "status", fb.UpdateDiscreteStatesResult: "update_discrete_states",
        fb.DoStepResult: "do_step", fb.Float64Values: "float64", fb.ClockValues: "clock",
        fb.SerializedFMUState: "serialized_fmu_state", fb.ObservableValues: "observables",
    }

    def Session(self, request_iterator: Iterator[fb.Call], context) -> Iterator[fb.Result]:
        sid: str | None = None
        inst: FmiInstance | None = None
        try:
            for call in request_iterator:
                kind = call.WhichOneof("call")
                msg = getattr(call, kind)
                if kind == "instantiate":
                    if sid is not None:
                        yield fb.Result(status=fb.Status(status=ERROR, message="stream already has an instance"))
                        continue
                    result, sid, inst = self._instantiate(msg)
                    yield fb.Result(instance=result)
                    continue
                if inst is None:
                    yield fb.Result(status=fb.Status(status=ERROR, message="instantiate first"))
                    continue
                if kind == "free_instance":
                    status = self._free(sid)
                    sid, inst = None, None
                    yield fb.Result(status=status)
                    continue
                t0 = time.perf_counter()
                out = self.calls[kind](inst, msg)
                # E42: time in the FMU, so the engine can separate the cost of the remote call
                yield fb.Result(**{self._RESULT_FIELD[type(out)]: out}, service_seconds=time.perf_counter() - t0)
        finally:
            if sid is not None:
                self._free(sid)
