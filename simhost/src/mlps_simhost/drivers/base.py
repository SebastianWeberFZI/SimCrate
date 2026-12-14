"""FMI-3.0-like driver interface of the Sim-Host.

A driver maps exactly the fmi3 subset that the Eclipse prototype uses via
``Fmi3CoSimInstance`` or the MLPS line protocol. The MLPS logic (which call
when, in which order) is NOT here but in :mod:`mlps_simhost.profile`. This
keeps the call sequence the same for all simulators - and thus identical to
the existing ``FmuQueueingResourceAdapter``.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class StepResult:
    event_handling_needed: bool
    terminate_requested: bool
    early_return: bool
    last_successful_time: float


@dataclass(frozen=True)
class ObservableSpec:
    """Description of an observable (E26).

    ``kind``: ``gauge`` (instantaneous value), ``counter`` (monotonic since the
    instance started) or ``last`` (value of the most recently served job or batch).
    """
    name: str
    unit: str = ""
    kind: str = "gauge"
    description: str = ""

    @staticmethod
    def from_dict(d: Mapping[str, object]) -> "ObservableSpec":
        return ObservableSpec(str(d["name"]), str(d.get("unit", "") or ""), str(d.get("kind", "gauge") or "gauge"),
                              str(d.get("description", "") or ""))


@dataclass(frozen=True)
class DiscreteUpdate:
    need_update: bool
    terminate: bool
    next_event_time_defined: bool
    next_event_time: float


class DriverError(RuntimeError):
    """A driver call failed (fmi3Error, ERR, process exit).

    ``status`` is the fmi3Status (2 Discard, 3 Error, 4 Fatal); the
    FMI 3 API (E17) passes it on to the client unchanged.
    """

    def __init__(self, message: str, status: int = 3) -> None:
        super().__init__(message)
        self.status = status


class Driver(ABC):
    """A simulator instance behind the fmi3 subset of the MLPS profile."""

    #: Short name for Describe (e.g. "fmi3-ctypes", "lineproto").
    kind: str = "abstract"

    @abstractmethod
    def instantiate(self, event_mode_used: bool, env: Mapping[str, str], *, instance_name: str | None = None,
                    visible: bool | None = None, logging_on: bool | None = None,
                    early_return_allowed: bool | None = None) -> None:
        """fmi3InstantiateCoSimulation. The keyword arguments come from the
        FMI 3 API (E17); ``None`` = driver default."""

    @abstractmethod
    def enter_initialization_mode(self, start_time: float) -> None: ...

    @abstractmethod
    def exit_initialization_mode(self) -> None: ...

    @abstractmethod
    def enter_event_mode(self) -> None: ...

    @abstractmethod
    def enter_step_mode(self) -> None: ...

    @abstractmethod
    def update_discrete_states(self) -> DiscreteUpdate: ...

    @abstractmethod
    def do_step(self, current_time: float, step_size: float) -> StepResult: ...

    @abstractmethod
    def get_float64(self, vr: int) -> float: ...

    @abstractmethod
    def set_float64(self, vr: int, value: float) -> None: ...

    @abstractmethod
    def set_binary(self, vr: int, value: bytes) -> None: ...

    @abstractmethod
    def set_clock(self, vr: int, active: bool) -> None: ...

    @abstractmethod
    def get_clock(self, vr: int) -> bool: ...

    @abstractmethod
    def get_state_text(self) -> str: ...

    @abstractmethod
    def set_state_text(self, text: str) -> None: ...

    @abstractmethod
    def close(self) -> None:
        """fmi3Terminate (if not done yet) and fmi3FreeInstance."""

    def terminate(self) -> None:
        """fmi3Terminate. Default: nothing to do, close() cleans up."""

    # E26: observables --------------------------------------------------------

    def observables(self) -> dict[str, float]:
        """All observables by (local) name, free of side effects.
        Default: none (simulator without the extension)."""
        return {}

    def observable_specs(self) -> list[ObservableSpec]:
        """Descriptions for :meth:`observables`; default: none."""
        return []

    def process_ids(self) -> list[int] | None:
        """X22: the operating system processes of this instance (child processes; their descendants are
        found from them). ``None``: an in-process driver (it counts towards the sim host itself); an
        empty list: a driver with child processes that has none alive right now."""
        return None

    def get_serialized_state(self) -> bytes:
        """fmi3GetFMUState + SerializedFMUStateSize + SerializeFMUState + FreeFMUState."""
        return self.get_state_text().encode("ascii")

    def set_serialized_state(self, data: bytes) -> None:
        """fmi3DeserializeFMUState + SetFMUState + FreeFMUState."""
        self.set_state_text(data.decode("ascii").rstrip("\0").strip())
