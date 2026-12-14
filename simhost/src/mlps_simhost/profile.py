"""MLPS profile (D35) - the call sequence of the existing FmuQueueingResourceAdapter.

This class is a port of
``de.fzi.mlps.wrapper.fmurs.FmuQueueingResourceAdapter`` (Eclipse prototype)
to the driver interface. Everything that builds Slingshot objects there
(ResourceDemandCalculated, ActiveResourceFinished, ActiveResourceStateUpdated,
job mapping) stays in the orchestrator; this module holds only what the
SIMULATOR sees. The order of the driver calls is deliberately the same, 1:1:
byte identity between both paths depends on it.

Variable assignment (MLPS profile v1/v2, mlps-profile.properties):
  vr 1 submitId, 2 submitDemand (v1), 3 completedId, 4 queueLength,
  5 nextCompletion, 6 busy, 7 processingRate, 8 submitJob (Binary, v2),
  9 submitClock (v2), 10 completedClock (v2)
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from .drivers.base import Driver, DriverError

VR_SUBMIT_ID = 1
VR_SUBMIT_DEMAND = 2
VR_COMPLETED_ID = 3
VR_QUEUE_LENGTH = 4
VR_NEXT_COMPLETION = 5
VR_BUSY = 6
VR_PROCESSING_RATE = 7
VR_SUBMIT_JOB = 8
VR_SUBMIT_CLOCK = 9
VR_COMPLETED_CLOCK = 10


@dataclass
class Completion:
    job_id: int
    time: float
    queue_length: int


@dataclass
class Submitted:
    job_id: int
    queue_length: int


@dataclass
class Observables:
    queue_length: float
    busy: float
    next_completion: float


@dataclass
class StepOutcome:
    completions: list[Completion] = field(default_factory=list)
    submitted: list[Submitted] = field(default_factory=list)
    clock: float = 0.0
    next_event_time: float = math.inf
    observables: Observables | None = None


class ProfileSession:
    """One simulator instance in MLPS profile v1 or v2."""

    def __init__(self, driver: Driver, profile_version: int = 2) -> None:
        if profile_version not in (1, 2):
            raise ValueError(f"MLPS profile v{profile_version} is not supported")
        self.driver = driver
        self.profile_version = profile_version
        self.clock = 0.0
        self.processing_rate = 1.0
        self._open = False

    # -- Lifecycle ---------------------------------------------------------

    def open(self, processing_rate: float, options: Mapping[str, str] | None = None,
             start_time: float = 0.0) -> StepOutcome:
        """Like ``FmuQueueingResourceAdapter.initialize``.

        Start time: the Eclipse adapter always initializes at 0.0. Another
        value is allowed here but does not change the call sequence.
        """
        v2 = self.profile_version >= 2
        self.driver.instantiate(event_mode_used=v2, env=dict(options or {}))
        self.driver.enter_initialization_mode(start_time)
        self.driver.exit_initialization_mode()
        if v2:
            self.driver.update_discrete_states()
            self.driver.enter_step_mode()
        self.clock = start_time
        self.processing_rate = processing_rate
        # Order as in the Eclipse adapter: rate AFTER the initialization.
        self.driver.set_float64(VR_PROCESSING_RATE, processing_rate)
        self._open = True
        return self._outcome([], [])

    def close(self) -> None:
        if self._open:
            self._open = False
            self.driver.close()

    # -- Step --------------------------------------------------------------

    def step(self, advance_to: float, submit: Sequence[tuple[int, float]] = ()) -> StepOutcome:
        """Advance to ``advance_to``, then enqueue jobs ``(id, raw_demand)``."""
        self._require_open()
        if advance_to < self.clock:
            raise ValueError(f"Conservative coupling violated: t={advance_to!r} < {self.clock!r}")
        completions: list[Completion] = []
        self._step_to(advance_to, completions)
        submitted: list[Submitted] = []
        for job_id, demand in submit:
            self._enqueue(int(job_id), float(demand))
            submitted.append(Submitted(int(job_id), int(self.driver.get_float64(VR_QUEUE_LENGTH))))
        return self._outcome(completions, submitted)

    def observe(self) -> Observables:
        self._require_open()
        return Observables(
            queue_length=self.driver.get_float64(VR_QUEUE_LENGTH),
            busy=self.driver.get_float64(VR_BUSY),
            next_completion=self.driver.get_float64(VR_NEXT_COMPLETION),
        )

    # -- State (D33/D90) ---------------------------------------------------

    def get_state(self) -> str:
        self._require_open()
        return self.driver.get_state_text().strip().replace("\0", "")

    def set_state(self, text: str) -> StepOutcome:
        self._require_open()
        if not text.startswith("MLPSRS1"):
            raise ValueError("Expected MLPSRS1 state text")
        self.driver.set_state_text(text)
        self.clock = float(text.split()[1])
        return self._outcome([], [])

    # -- internal ----------------------------------------------------------

    def _step_to(self, target: float, completions: list[Completion]) -> None:
        """``FmuQueueingResourceAdapter.stepTo`` (without the finished branch:
        after SimulationFinished the orchestrator does not call any more)."""
        while self.clock < target:
            result = self.driver.do_step(self.clock, target - self.clock)
            self.clock = result.last_successful_time
            if result.early_return:
                if self.profile_version >= 2:
                    self.driver.enter_event_mode()
                    if not self.driver.get_clock(VR_COMPLETED_CLOCK):
                        raise DriverError("MLPS profile v2: early return without active completedClock.")
                    completions.append(self._completion())
                    self.driver.update_discrete_states()
                    self.driver.enter_step_mode()
                else:
                    completions.append(self._completion())
        if target > self.clock:
            self.clock = target

    def _completion(self) -> Completion:
        # Order as handleCompletion + stateUpdate in the Eclipse adapter.
        job_id = int(self.driver.get_float64(VR_COMPLETED_ID))
        queue_length = int(self.driver.get_float64(VR_QUEUE_LENGTH))
        return Completion(job_id, self.clock, queue_length)

    def _enqueue(self, job_id: int, demand: float) -> None:
        if self.profile_version >= 2:
            descriptor = struct.pack("<dd", float(job_id), demand)
            self.driver.enter_event_mode()
            self.driver.set_binary(VR_SUBMIT_JOB, descriptor)
            self.driver.set_clock(VR_SUBMIT_CLOCK, True)
            self.driver.update_discrete_states()
            self.driver.enter_step_mode()
        else:
            self.driver.set_float64(VR_SUBMIT_ID, float(job_id))
            self.driver.set_float64(VR_SUBMIT_DEMAND, demand)

    def _outcome(self, completions: list[Completion], submitted: list[Submitted]) -> StepOutcome:
        obs = self.observe()
        return StepOutcome(
            completions=completions,
            submitted=submitted,
            clock=self.clock,
            next_event_time=obs.next_completion,
            observables=obs,
        )

    def _require_open(self) -> None:
        if not self._open:
            raise DriverError("Session is not open")
