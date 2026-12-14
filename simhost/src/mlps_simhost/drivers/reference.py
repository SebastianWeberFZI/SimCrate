"""Reference driver: MlpsQueueingRs in pure Python.

Line-by-line port of ``MlpsQueueingRs.c`` (processor sharing, one active
resource, optional EWMA aggregation per C7/D50, state MLPSRS1).
Purpose: test oracle for the C build on Linux, and a simulator without a
compiler for development and demo. The arithmetic follows the C order
operation by operation, so the results are bit-identical.
"""
from __future__ import annotations

import math
import re
from typing import Mapping

from .base import DiscreteUpdate, Driver, DriverError, ObservableSpec, StepResult

MAX_JOBS = 4096

#: E26: observables as in MlpsQueueingRs.c (vr 11-29), same order. The descriptions
#: must equal sims/coarse/modelDescription.xml (test_zustandsgroessen_katalog).
OBSERVABLES = [
    ObservableSpec("submitted", "1", "counter", "jobs enqueued since the start of the instance"),
    ObservableSpec("completed", "1", "counter", "jobs completed since the start of the instance"),
    ObservableSpec("busyTime", "s", "counter", "time with at least one job"),
    ObservableSpec("queueArea", "s", "counter", "integral of the number of jobs over time"),
    ObservableSpec("elapsed", "s", "gauge", "time since the start of observation"),
    ObservableSpec("utilizationMean", "1", "gauge", "utilization since the start of observation (busyTime/elapsed)"),
    ObservableSpec("queueLengthMean", "1", "gauge", "mean number of jobs since the start of observation"),
    ObservableSpec("throughputMean", "1/s", "gauge", "completions per second since the start of observation"),
    ObservableSpec("remainingWork", "s", "gauge", "sum of the remaining service times"),
    ObservableSpec("serviceTimeLast", "s", "last", "service time of the most recently enqueued job"),
    ObservableSpec("serviceTimeMean", "s", "gauge", "mean service time of the enqueued jobs"),
    ObservableSpec("serviceTimeMax", "s", "gauge", "largest service time"),
    ObservableSpec("demandLast", "1", "last", "raw demand of the most recently enqueued job"),
    ObservableSpec("demandTotal", "1", "counter", "sum of the raw demands"),
    ObservableSpec("responseTimeLast", "s", "last", "residence time of the most recently completed job (excluding jobs taken over)"),
    ObservableSpec("responseTimeMean", "s", "gauge", "mean residence time of the instance's own jobs"),
    ObservableSpec("responseTimeMax", "s", "gauge", "largest residence time of the instance's own jobs"),
    ObservableSpec("ewmaDemand", "1", "gauge", "EWMA mean of the demands (C7; NaN without aggregation)"),
    ObservableSpec("processingRate", "1/s", "gauge", "effective service rate"),
]


class _Obs:
    """E26: observation like ``Obs`` in MlpsQueueingRs.c."""

    def __init__(self) -> None:
        self.start = 0.0
        self.submitted = 0.0
        self.completed = 0.0
        self.busy_time = 0.0
        self.queue_area = 0.0
        self.service_last = 0.0
        self.service_total = 0.0
        self.service_max = 0.0
        self.demand_last = 0.0
        self.demand_total = 0.0
        self.response_last = 0.0
        self.response_total = 0.0
        self.response_max = 0.0
        self.response_count = 0.0


def _ratio(a: float, b: float) -> float:
    return a / b if b > 0.0 else math.nan


def _truthy(value: str | None) -> bool:
    return value is not None and value != "" and value[0] not in ("0", "f", "F")


def _fmt(x: float) -> str:
    return format(x, ".17g")


class ReferenceQueueingDriver(Driver):
    kind = "reference"

    def __init__(self) -> None:
        self.time = 0.0
        self.jobs: list[list[float]] = []  # [id, remaining, arrival (E26)]
        self.pending_id = -1.0
        self.completed_id = -1.0
        self.processing_rate = 1.0
        self.event_mode_used = False
        self.submit_clock_active = False
        self.completed_clock_active = False
        self.has_pending_binary = False
        self.bin_id = 0.0
        self.bin_demand = 0.0
        self.aggregate = False
        self.alpha = 0.1
        self.ewma = 0.0
        self.ewma_init = False
        self.obs = _Obs()

    # Model --------------------------------------------------------------

    def _effective_demand(self, raw: float) -> float:
        if not self.aggregate:
            return raw
        if not self.ewma_init:
            self.ewma = raw
            self.ewma_init = True
        else:
            self.ewma = self.alpha * raw + (1.0 - self.alpha) * self.ewma
        return self.ewma

    def _next_completion_abs(self) -> float:
        if not self.jobs:
            return math.inf
        min_rem = self.jobs[0][1]
        for job in self.jobs[1:]:
            if job[1] < min_rem:
                min_rem = job[1]
        return self.time + min_rem * len(self.jobs)

    def _advance(self, target: float) -> bool:
        while self.time < target:
            if not self.jobs:
                self.time = target
                return False
            completion = self._next_completion_abs()
            dt = (completion if completion <= target else target) - self.time
            share = dt / len(self.jobs)
            for job in self.jobs:
                job[1] -= share
            self.time += dt
            self.obs.busy_time += dt
            self.obs.queue_area += dt * float(len(self.jobs))
            if completion <= target:
                done = 0
                for i in range(1, len(self.jobs)):
                    if self.jobs[i][1] < self.jobs[done][1]:
                        done = i
                self._obs_complete(self.jobs[done])
                self.completed_id = self.jobs[done][0]
                del self.jobs[done]
                return True
        return False

    def _enqueue(self, job_id: float, raw: float) -> None:
        if len(self.jobs) >= MAX_JOBS:
            raise DriverError("MAX_JOBS reached (fmi3Error)")
        service = self._effective_demand(raw) / self.processing_rate
        self.jobs.append([job_id, service, self.time])
        o = self.obs
        o.submitted += 1.0
        o.demand_last = raw
        o.demand_total += raw
        o.service_last = service
        o.service_total += service
        if service > o.service_max:
            o.service_max = service

    def _obs_complete(self, job: list[float]) -> None:
        o = self.obs
        o.completed += 1.0
        if not math.isnan(job[2]):
            r = self.time - job[2]
            o.response_last = r
            o.response_total += r
            o.response_count += 1.0
            if r > o.response_max:
                o.response_max = r

    # Driver -------------------------------------------------------------

    def instantiate(self, event_mode_used: bool, env: Mapping[str, str], *, instance_name: str | None = None,
                    visible: bool | None = None, logging_on: bool | None = None,
                    early_return_allowed: bool | None = None) -> None:
        self.__init__()
        self.event_mode_used = event_mode_used
        self.aggregate = _truthy(env.get("MLPS_COARSE_AGGREGATE"))
        alpha = env.get("MLPS_COARSE_ALPHA")
        self.alpha = float(alpha) if alpha is not None else 0.1
        if not (0.0 < self.alpha <= 1.0):
            self.alpha = 0.1

    def enter_initialization_mode(self, start_time: float) -> None:
        self.time = start_time
        self.obs.start = start_time

    def exit_initialization_mode(self) -> None:
        pass

    def close(self) -> None:
        pass

    def enter_event_mode(self) -> None:
        pass

    def enter_step_mode(self) -> None:
        pass

    def update_discrete_states(self) -> DiscreteUpdate:
        if self.submit_clock_active and self.has_pending_binary:
            self._enqueue(self.bin_id, self.bin_demand)
            self.submit_clock_active = False
            self.has_pending_binary = False
        nxt = self._next_completion_abs()
        return DiscreteUpdate(False, False, math.isfinite(nxt), nxt)

    def do_step(self, current_time: float, step_size: float) -> StepResult:
        target = self.time + step_size
        completed = self._advance(target)
        if self.event_mode_used and completed:
            self.completed_clock_active = True
        return StepResult(self.event_mode_used and completed, False, completed, self.time)

    def get_float64(self, vr: int) -> float:
        if vr == 3:
            return self.completed_id
        if vr == 4:
            return float(len(self.jobs))
        if vr == 5:
            return self._next_completion_abs()
        if vr == 6:
            return 1.0 if self.jobs else 0.0
        return 0.0

    def set_float64(self, vr: int, value: float) -> None:
        if vr == 1:
            self.pending_id = value
        elif vr == 2:
            if self.pending_id >= 0.0 and len(self.jobs) < MAX_JOBS:
                self._enqueue(self.pending_id, value)
                self.pending_id = -1.0
            else:
                raise DriverError("submitDemand without submitId, or capacity exhausted")
        elif vr == 7:
            self.processing_rate = value
        else:
            raise DriverError(f"vr {vr} cannot be set")

    def set_binary(self, vr: int, value: bytes) -> None:
        import struct
        if vr != 8 or len(value) != 16:
            raise DriverError("submitJob expects 16 bytes")
        self.bin_id, self.bin_demand = struct.unpack("<dd", value)
        self.has_pending_binary = True

    def set_clock(self, vr: int, active: bool) -> None:
        if vr != 9:
            raise DriverError(f"clock vr {vr} cannot be set")
        self.submit_clock_active = active

    def get_clock(self, vr: int) -> bool:
        if vr != 10:
            raise DriverError(f"clock vr {vr} cannot be read")
        active = self.completed_clock_active
        self.completed_clock_active = False
        return active

    def get_state_text(self) -> str:
        parts = [f"MLPSRS1 {_fmt(self.time)} {len(self.jobs)}"]
        parts += [f"{_fmt(j[0])}:{_fmt(j[1])}" for j in self.jobs]
        return " ".join(parts)

    def set_state_text(self, text: str) -> None:
        # Replica of fmi3DeserializeFMUState + fmi3SetFMUState in C,
        # including two quirks that byte identity requires:
        #  1. sscanf(" %lf:%lf%n") per job; a third field (D90, ":soll", the target)
        #     is skipped (E27; before, the next job failed on it,
        #     finding E5.2).
        #  2. SetFMUState copies the deserialized instance and keeps rate,
        #     event mode, observation and the EWMA aggregation (C7/D50) with
        #     its running mean, because the text state carries none (E27;
        #     before, aggregation was off afterwards, finding E5.1).
        m = _HEADER.match(text)
        if m is None:
            raise DriverError("only MLPSRS1 is supported (fmi3Error)")
        time = float(m.group(1))
        n = int(m.group(2))
        if not 0 <= n <= MAX_JOBS:
            raise DriverError("MLPSRS1: job count outside [0, MAX_JOBS] (fmi3Error)")
        pos = m.end()
        jobs = []
        for _ in range(n):
            jm = _JOB.match(text, pos)
            if jm is None:
                raise DriverError("MLPSRS1: job not readable (fmi3Error)")
            jobs.append([_cfloat(jm.group(1)), _cfloat(jm.group(2)), math.nan])
            pos = jm.end()
        self.time = time
        self.jobs = jobs
        self.pending_id = -1.0
        self.completed_id = -1.0
        self.submit_clock_active = False
        self.completed_clock_active = False
        self.has_pending_binary = False
        # E27: aggregate, alpha, ewma, ewma_init stay (configuration and mean of the instance)
        # E26: the observation belongs to the instance (as in fmi3SetFMUState)
        if self.obs.submitted == 0.0 and self.obs.completed == 0.0:
            self.obs.start = self.time

    # E26: observables --------------------------------------------------------

    def observables(self) -> dict[str, float]:
        o = self.obs
        elapsed = self.time - o.start
        remaining = 0.0
        for job in self.jobs:
            remaining += job[1]
        nan = math.nan
        values = [
            o.submitted, o.completed, o.busy_time, o.queue_area, elapsed,
            _ratio(o.busy_time, elapsed), _ratio(o.queue_area, elapsed), _ratio(o.completed, elapsed),
            remaining,
            o.service_last if o.submitted > 0.0 else nan,
            _ratio(o.service_total, o.submitted),
            o.service_max if o.submitted > 0.0 else nan,
            o.demand_last if o.submitted > 0.0 else nan,
            o.demand_total,
            o.response_last if o.response_count > 0.0 else nan,
            _ratio(o.response_total, o.response_count),
            o.response_max if o.response_count > 0.0 else nan,
            self.ewma if (self.aggregate and self.ewma_init) else nan,
            self.processing_rate,
        ]
        return {spec.name: v for spec, v in zip(OBSERVABLES, values, strict=True)}

    def observable_specs(self) -> list[ObservableSpec]:
        return list(OBSERVABLES)


_FLOAT = r"[+-]?(?:inf(?:inity)?|nan|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
_HEADER = re.compile(r"MLPSRS1\s+(" + _FLOAT + r")\s+([+-]?\d+)", re.IGNORECASE)
_JOB = re.compile(r"\s*(" + _FLOAT + r"):(" + _FLOAT + r")(?::" + _FLOAT + r")?", re.IGNORECASE)


def _cfloat(token: str) -> float:
    return float(token)
