"""Driver for an FMI 3.0 co-simulation library (.so/.dll) via ctypes.

Mirrors ``de.fzi.mlps.fmi.master.Fmi3CoSimInstance`` of the Eclipse prototype.
The signatures follow the MLPS FMUs (booleans as int or char, as in
MlpsQueueingRs.c); for third-party FMUs with a real fmi3Boolean (1 byte) this
is call-compatible on x86_64.
"""
from __future__ import annotations

import ctypes as C
import os
import threading
from pathlib import Path
from typing import Mapping

from .base import DiscreteUpdate, Driver, DriverError, ObservableSpec, StepResult

_ENV_LOCK = threading.Lock()
_VOIDP = C.c_void_p


class Fmi3Library:
    """A loaded FMU library with declared signatures."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lib = C.CDLL(str(self.path))
        L = self.lib
        L.fmi3InstantiateCoSimulation.restype = _VOIDP
        L.fmi3InstantiateCoSimulation.argtypes = [
            C.c_char_p, C.c_char_p, C.c_char_p, C.c_int, C.c_int, C.c_int, C.c_int,
            C.POINTER(C.c_uint32), C.c_size_t, _VOIDP, _VOIDP, _VOIDP]
        L.fmi3FreeInstance.argtypes = [_VOIDP]
        L.fmi3FreeInstance.restype = None
        L.fmi3EnterInitializationMode.argtypes = [_VOIDP, C.c_int, C.c_double, C.c_double, C.c_int, C.c_double]
        L.fmi3ExitInitializationMode.argtypes = [_VOIDP]
        L.fmi3Terminate.argtypes = [_VOIDP]
        L.fmi3DoStep.argtypes = [_VOIDP, C.c_double, C.c_double, C.c_int, C.POINTER(C.c_char),
                                 C.POINTER(C.c_char), C.POINTER(C.c_char), C.POINTER(C.c_double)]
        L.fmi3EnterEventMode.argtypes = [_VOIDP]
        L.fmi3EnterStepMode.argtypes = [_VOIDP]
        L.fmi3SetClock.argtypes = [_VOIDP, C.POINTER(C.c_uint32), C.c_size_t, C.POINTER(C.c_char)]
        L.fmi3GetClock.argtypes = [_VOIDP, C.POINTER(C.c_uint32), C.c_size_t, C.POINTER(C.c_char)]
        L.fmi3SetBinary.argtypes = [_VOIDP, C.POINTER(C.c_uint32), C.c_size_t, C.POINTER(C.c_size_t),
                                    C.POINTER(C.POINTER(C.c_uint8)), C.c_size_t]
        L.fmi3UpdateDiscreteStates.argtypes = [_VOIDP] + [C.POINTER(C.c_char)] * 5 + [C.POINTER(C.c_double)]
        L.fmi3GetFMUState.argtypes = [_VOIDP, C.POINTER(_VOIDP)]
        L.fmi3SetFMUState.argtypes = [_VOIDP, _VOIDP]
        L.fmi3FreeFMUState.argtypes = [_VOIDP, C.POINTER(_VOIDP)]
        L.fmi3SerializedFMUStateSize.argtypes = [_VOIDP, _VOIDP, C.POINTER(C.c_size_t)]
        L.fmi3SerializeFMUState.argtypes = [_VOIDP, _VOIDP, C.c_char_p, C.c_size_t]
        L.fmi3DeserializeFMUState.argtypes = [_VOIDP, C.c_char_p, C.c_size_t, C.POINTER(_VOIDP)]
        L.fmi3GetFloat64.argtypes = [_VOIDP, C.POINTER(C.c_uint32), C.c_size_t, C.POINTER(C.c_double), C.c_size_t]
        L.fmi3SetFloat64.argtypes = [_VOIDP, C.POINTER(C.c_uint32), C.c_size_t, C.POINTER(C.c_double), C.c_size_t]


#: Outputs of the MLPS profile (D35); in the engine they keep the names queueLength,
#: busy, nextCompletion and are not additional observables (E26).
PROFILE_VRS = frozenset({3, 4, 5, 6, 10})


def read_observable_variables(model_description: Path) -> list[tuple[int, ObservableSpec]]:
    """Float64 outputs outside the MLPS profile from modelDescription.xml (E26).

    The kind (gauge/counter/last) is given in the annotation ``de.fzi.mlps.observable``
    as ``kind=...``; without it, ``gauge`` applies.
    """
    import xml.etree.ElementTree as ET
    root = ET.parse(model_description).getroot()
    out: list[tuple[int, ObservableSpec]] = []
    for var in root.iter("Float64"):
        if var.get("causality") != "output":
            continue
        vr = int(var.get("valueReference", "-1"))
        if vr in PROFILE_VRS:
            continue
        kind = "gauge"
        for ann in var.iter("Annotation"):
            if ann.get("type") == "de.fzi.mlps.observable" and ann.text:
                for part in ann.text.split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == "kind" and v:
                        kind = v.strip()
        out.append((vr, ObservableSpec(var.get("name", f"vr{vr}"), var.get("unit", "") or "", kind,
                                       var.get("description", "") or "")))
    return out


def find_model_description(library: Path, configured: str | None = None) -> Path | None:
    """modelDescription.xml: configured, next to the library, or one level above."""
    cands = [Path(configured)] if configured else []
    lib = Path(library)
    cands += [lib.parent / "modelDescription.xml", lib.parent.parent / "modelDescription.xml"]
    for c in cands:
        if c.is_file():
            return c
    return None


def _check(name: str, status: int) -> None:
    if status != 0:
        raise DriverError(f"{name} failed with fmi3Status={status}", status)


def _flag(c: C.c_char) -> bool:
    return c.value not in (b"\x00", b"")


class Fmi3CtypesDriver(Driver):
    kind = "fmi3-ctypes"

    def __init__(self, library: Path, model_identifier: str, instantiation_token: str,
                 resource_path: str = "", model_description: str | None = None) -> None:
        self._lib = Fmi3Library(library)
        md = find_model_description(Path(library), model_description)
        self._obs_vars = read_observable_variables(md) if md is not None else []
        self._model = model_identifier
        self._token = instantiation_token
        self._resources = resource_path
        self._inst: int | None = None
        self._terminated = False

    # Lifecycle -----------------------------------------------------------

    def instantiate(self, event_mode_used: bool, env: Mapping[str, str], *, instance_name: str | None = None,
                    visible: bool | None = None, logging_on: bool | None = None,
                    early_return_allowed: bool | None = None) -> None:
        # The MLPS FMUs read options via getenv() in Instantiate (e.g.
        # MLPS_COARSE_AGGREGATE). Set the environment, instantiate, restore the
        # environment - under a lock, because it is process-wide.
        with _ENV_LOCK:
            saved = {k: os.environ.get(k) for k in env}
            try:
                for k, v in env.items():
                    os.environ[k] = v
                inst = self._lib.lib.fmi3InstantiateCoSimulation(
                    (instance_name or self._model).encode(), self._token.encode(), self._resources.encode(),
                    1 if visible is None or visible else 0, 1 if logging_on else 0,
                    1 if event_mode_used else 0,
                    1 if early_return_allowed is None or early_return_allowed else 0, None, 0, None, None, None)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        if not inst:
            raise DriverError("fmi3InstantiateCoSimulation returned null (check token/library).")
        self._inst = inst

    def enter_initialization_mode(self, start_time: float) -> None:
        _check("fmi3EnterInitializationMode",
               self._lib.lib.fmi3EnterInitializationMode(self._inst, 0, 0.0, start_time, 0, 0.0))

    def exit_initialization_mode(self) -> None:
        _check("fmi3ExitInitializationMode", self._lib.lib.fmi3ExitInitializationMode(self._inst))

    def close(self) -> None:
        if self._inst:
            if not self._terminated:
                self._lib.lib.fmi3Terminate(self._inst)
            self._lib.lib.fmi3FreeInstance(self._inst)
            self._inst = None

    def terminate(self) -> None:
        if self._inst and not self._terminated:
            self._terminated = True
            _check("fmi3Terminate", self._lib.lib.fmi3Terminate(self._inst))

    # Modes ---------------------------------------------------------------

    def enter_event_mode(self) -> None:
        _check("fmi3EnterEventMode", self._lib.lib.fmi3EnterEventMode(self._inst))

    def enter_step_mode(self) -> None:
        _check("fmi3EnterStepMode", self._lib.lib.fmi3EnterStepMode(self._inst))

    def update_discrete_states(self) -> DiscreteUpdate:
        need, term, nom, val, defined = (C.c_char() for _ in range(5))
        nxt = C.c_double()
        _check("fmi3UpdateDiscreteStates", self._lib.lib.fmi3UpdateDiscreteStates(
            self._inst, C.byref(need), C.byref(term), C.byref(nom), C.byref(val), C.byref(defined), C.byref(nxt)))
        return DiscreteUpdate(_flag(need), _flag(term), _flag(defined), nxt.value)

    def do_step(self, current_time: float, step_size: float) -> StepResult:
        ev, term, early = C.c_char(), C.c_char(), C.c_char()
        last = C.c_double()
        status = self._lib.lib.fmi3DoStep(self._inst, current_time, step_size, 0,
                                          C.byref(ev), C.byref(term), C.byref(early), C.byref(last))
        if status == 2:
            raise DriverError(f"fmi3DoStep: DISCARD at t={current_time!r}", 2)
        _check("fmi3DoStep", status)
        return StepResult(_flag(ev), _flag(term), _flag(early), last.value)

    # Variables -----------------------------------------------------------

    def get_float64(self, vr: int) -> float:
        vrs = (C.c_uint32 * 1)(vr)
        out = (C.c_double * 1)()
        _check("fmi3GetFloat64", self._lib.lib.fmi3GetFloat64(self._inst, vrs, 1, out, 1))
        return out[0]

    def set_float64(self, vr: int, value: float) -> None:
        vrs = (C.c_uint32 * 1)(vr)
        vals = (C.c_double * 1)(value)
        _check("fmi3SetFloat64", self._lib.lib.fmi3SetFloat64(self._inst, vrs, 1, vals, 1))

    def set_binary(self, vr: int, value: bytes) -> None:
        vrs = (C.c_uint32 * 1)(vr)
        sizes = (C.c_size_t * 1)(len(value))
        buf = (C.c_uint8 * len(value)).from_buffer_copy(value)
        ptrs = (C.POINTER(C.c_uint8) * 1)(C.cast(buf, C.POINTER(C.c_uint8)))
        _check("fmi3SetBinary", self._lib.lib.fmi3SetBinary(self._inst, vrs, 1, sizes, ptrs, 1))

    def set_clock(self, vr: int, active: bool) -> None:
        vrs = (C.c_uint32 * 1)(vr)
        vals = (C.c_char * 1)(b"\x01" if active else b"\x00")
        _check("fmi3SetClock", self._lib.lib.fmi3SetClock(self._inst, vrs, 1, vals))

    def get_clock(self, vr: int) -> bool:
        vrs = (C.c_uint32 * 1)(vr)
        vals = (C.c_char * 1)()
        _check("fmi3GetClock", self._lib.lib.fmi3GetClock(self._inst, vrs, 1, vals))
        return vals[0] != b"\x00"

    # State ---------------------------------------------------------------

    def get_serialized_state(self) -> bytes:
        L = self._lib.lib
        state = _VOIDP()
        _check("fmi3GetFMUState", L.fmi3GetFMUState(self._inst, C.byref(state)))
        try:
            size = C.c_size_t()
            _check("fmi3SerializedFMUStateSize", L.fmi3SerializedFMUStateSize(self._inst, state, C.byref(size)))
            buf = C.create_string_buffer(size.value)
            _check("fmi3SerializeFMUState", L.fmi3SerializeFMUState(self._inst, state, buf, size.value))
        finally:
            L.fmi3FreeFMUState(self._inst, C.byref(state))
        return buf.raw

    def set_serialized_state(self, data: bytes) -> None:
        L = self._lib.lib
        state = _VOIDP()
        _check("fmi3DeserializeFMUState", L.fmi3DeserializeFMUState(self._inst, data, len(data), C.byref(state)))
        try:
            _check("fmi3SetFMUState", L.fmi3SetFMUState(self._inst, state))
        finally:
            L.fmi3FreeFMUState(self._inst, C.byref(state))

    def get_state_text(self) -> str:
        return self.get_serialized_state().decode("ascii").strip().replace("\0", "")

    def set_state_text(self, text: str) -> None:
        self.set_serialized_state((text + "\0").encode("ascii"))

    # E26: observables --------------------------------------------------------

    def observables(self) -> dict[str, float]:
        if self._inst is None or not self._obs_vars:
            return {}
        n = len(self._obs_vars)
        vrs = (C.c_uint32 * n)(*[vr for vr, _ in self._obs_vars])
        vals = (C.c_double * n)()
        _check("fmi3GetFloat64", self._lib.lib.fmi3GetFloat64(self._inst, vrs, n, vals, n))
        return {spec.name: vals[i] for i, (_, spec) in enumerate(self._obs_vars)}

    def observable_specs(self) -> list[ObservableSpec]:
        return [spec for _, spec in self._obs_vars]
