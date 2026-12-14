"""Composite simulator: several simulators behind ONE interface (X21, E51).

The orchestrator and the engine see one level with one endpoint, the Simulator API v1 and the
FMI 3 API like every other level; the hub allocates its slots. Behind it the composite drives
its parts in their own services over the FMI 3 API (``remote.py``) and leases their slots from
the hub, so the central allocation stays intact.

Coupling (passive, "observer"): the PRIMARY part receives every call of the client unchanged -
its results are those of the primary alone, byte for byte. Every OBSERVER receives the same jobs
(submitJob, or submitId/submitDemand in profile v1) and the processing rate, is advanced to the
primary's time before each job, and contributes its observables under ``<prefix>.<name>``; its
completions are not used. This is exact for outputs that depend only on the job (e.g. the DRAM
energy of the job's access batch in dramsys), not for a feedback of the observer on the timing.
A failing observer fails the instance: the composite exists for the observer's output.

Configuration (``driver: composite``)::

    composite:
      hub: http://127.0.0.1:8090/api/v1/      # leases of the parts (default: env MLPS_HUB)
      wait_s: 600                             # longest wait for a part's slot (< engine FMI timeout 900 s)
      primary: {level: renode}                # or {endpoint: "127.0.0.1:50053"} without the hub
      observers:
        - {level: dramsys, prefix: dramsys}

State transfer (switch into/out of the composite level) goes to the primary only; the observers
start empty at the time of the transferred state. Job descriptors (E39): the composite declares
the longest format of its parts (``mlps.format.submitJob`` in its configuration); every part gets
the descriptor in the length its own service declares, the primary exactly as when it runs alone.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping

from ..profile import (VR_COMPLETED_CLOCK, VR_COMPLETED_ID, VR_PROCESSING_RATE, VR_QUEUE_LENGTH, VR_SUBMIT_CLOCK,
                       VR_SUBMIT_DEMAND, VR_SUBMIT_ID, VR_SUBMIT_JOB)
from .base import DiscreteUpdate, Driver, DriverError, ObservableSpec, StepResult
from .remote import RemoteFmi3Driver

LOG = logging.getLogger("mlps_simhost.composite")
_PREFIX_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


class HubLease:
    """A slot of a part from the simulator hub, with heartbeats until it is released."""

    def __init__(self, hub: str, level: str, run: str, wait_s: float) -> None:
        base = hub.rstrip("/")
        self.hub = (base if base.endswith("/api/v1") else base + "/api/v1") + "/"   # MLPS_HUB is host:port only
        self.level = level
        self.lost: str | None = None   # why the hub no longer knows the lease (expired, hub restarted)
        info = self._json("GET", "info") or {}
        ttl = float(info.get("ttlS") or 60.0)
        lease = self._json("POST", "leases", {"level": level, "run": run, "wait": min(wait_s, 300.0)})
        waited = min(wait_s, 300.0)
        while lease.get("state") == "queued" and waited < wait_s:
            step = min(300.0, wait_s - waited)
            lease = self._json("GET", f"leases/{lease['id']}?wait={step:g}")
            waited += step
        self.id = str(lease.get("id"))
        if lease.get("state") != "granted" or not lease.get("endpoint"):
            self.release()
            raise DriverError(f"composite: no slot for {level} in the hub within {wait_s:g} s "
                              f"(state {lease.get('state')})")
        self.endpoint = str(lease["endpoint"])
        self._stop = threading.Event()
        self._beat = threading.Thread(target=self._heartbeat, args=(max(2.0, ttl / 4.0),), daemon=True,
                                      name=f"lease-{level}")
        self._beat.start()

    def _json(self, method: str, path: str, body: Any = None, timeout: float = 330.0) -> Any:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.hub + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            err = DriverError(f"composite: hub {method} {path}: {e.code} {e.read().decode(errors='replace')}")
            err.http_status = e.code   # type: ignore[attr-defined]
            raise err from None
        except OSError as e:
            raise DriverError(f"composite: hub {method} {path} not reachable: {e}") from None
        except ValueError as e:   # a malformed answer
            raise DriverError(f"composite: hub {method} {path}: {e}") from None
        return json.loads(raw) if raw else None

    def _heartbeat(self, period: float) -> None:
        while not self._stop.wait(period):
            try:
                lease = self._json("PUT", f"leases/{self.id}", {}, timeout=10.0)
                if isinstance(lease, dict) and lease.get("state") not in (None, "granted"):
                    self.lost = f"lease {self.id} ({self.level}) is {lease.get('state')}"
            except DriverError as e:
                if getattr(e, "http_status", None) in (404, 410):   # expired or the hub restarted
                    self.lost = f"lease {self.id} ({self.level}) is no longer known to the hub"
                    LOG.error("Composite part %s: %s", self.level, self.lost)
                    return
                LOG.warning("Heartbeat of the lease %s (%s) failed: %s", self.id, self.level, e)

    def release(self) -> None:
        stop = getattr(self, "_stop", None)
        if stop is not None:
            stop.set()
        try:
            if getattr(self, "id", None):
                self._json("DELETE", f"leases/{self.id}")
        except DriverError as e:
            LOG.warning("Releasing the lease %s (%s) failed: %s", getattr(self, "id", "?"), self.level, e)


@dataclass
class _Part:
    name: str
    driver: Driver
    prefix: str = ""
    lease: HubLease | None = None
    clock: float = 0.0
    jobs: int = 0
    #: bytes of the job descriptor the part takes (E39: 16 = id, rawDemand; 24 = with memBytes)
    descriptor: int = 16

    def job(self, descriptor: bytes) -> bytes:
        return descriptor[:self.descriptor] if len(descriptor) > self.descriptor else descriptor


def descriptor_bytes(properties: Mapping[str, str]) -> int:
    """Length of the submitJob descriptor from ``mlps.format.submitJob`` (``float64le:id,rawDemand[,memBytes]``)."""
    fmt = str(properties.get("mlps.format.submitJob", "") or "")
    fields = [f for f in fmt.partition(":")[2].split(",") if f.strip()] if fmt.startswith("float64le:") else []
    return 8 * max(2, len(fields))


class CompositeDriver(Driver):
    """Primary + observers behind the driver interface (see module)."""

    kind = "composite"

    def __init__(self, config: Mapping[str, Any], run_label: str = "composite") -> None:
        self.config = dict(config)
        self.run_label = run_label
        self.hub = str(self.config.get("hub") or os.environ.get("MLPS_HUB", "")).strip()
        # below the engine's timeout for an FMI answer (mlps.fmi.timeoutS, 900 s): a run whose parts do not
        # come in time fails with this message instead of a timeout; the hub grants a composite only when its
        # part levels have free slots (X21), so a long wait is the exception
        self.wait_s = float(self.config.get("wait_s", 600))
        prim = self.config.get("primary") or {}
        obs = self.config.get("observers") or []
        if not isinstance(prim, Mapping) or not (prim.get("level") or prim.get("endpoint")):
            raise DriverError("composite: primary needs level or endpoint")
        if not isinstance(obs, list) or not obs:
            raise DriverError("composite: at least one observer {level|endpoint, prefix}")
        prefixes = [str(o.get("prefix") or o.get("level") or "") for o in obs]
        if len(set(prefixes)) != len(prefixes) or any(not p or set(p) - _PREFIX_OK for p in prefixes):
            raise DriverError(f"composite: observer prefixes must be unique names [A-Za-z0-9_-]: {prefixes}")
        self._spec_primary = dict(prim)
        self._spec_observers = [dict(o, prefix=p) for o, p in zip(obs, prefixes)]
        self.primary: _Part | None = None
        self.observers: list[_Part] = []
        self.v2 = True
        self.clock = 0.0
        self._pending_job: bytes | None = None
        self._pending_id: float | None = None

    # -- parts -------------------------------------------------------------------

    def _part(self, spec: Mapping[str, Any], prefix: str = "") -> _Part:
        lease = None
        endpoint = spec.get("endpoint")
        if not endpoint:
            if not self.hub:
                raise DriverError(f"composite: part {spec.get('level')} needs the hub (composite.hub or MLPS_HUB)")
            lease = HubLease(self.hub, str(spec["level"]), self.run_label, self.wait_s)
            endpoint = lease.endpoint
        name = str(spec.get("level") or endpoint)
        LOG.info("Composite part %s at %s%s", name, endpoint, f" (observer {prefix})" if prefix else " (primary)")
        driver = RemoteFmi3Driver(str(endpoint))
        part = _Part(name, driver, prefix, lease)
        try:
            part.descriptor = descriptor_bytes(driver.description().properties)
        except DriverError:
            driver.close()
            if lease is not None:
                lease.release()
            raise
        return part

    def _check_leases(self) -> None:
        for p in self._parts():
            if p.lease is not None and p.lease.lost:
                raise DriverError(f"composite: {p.lease.lost} - the part slot may be taken by another run")

    def _parts(self) -> list[_Part]:
        return ([self.primary] if self.primary else []) + self.observers

    def _advance(self, part: _Part, target: float) -> None:
        """Bring an observer to ``target`` like ProfileSession._step_to; its completions are dropped."""
        d = part.driver
        while part.clock < target:
            r = d.do_step(part.clock, target - part.clock)
            part.clock = r.last_successful_time
            if r.early_return:
                if self.v2:
                    d.enter_event_mode()
                    d.get_clock(VR_COMPLETED_CLOCK)
                    d.get_float64(VR_COMPLETED_ID)
                    d.get_float64(VR_QUEUE_LENGTH)
                    d.update_discrete_states()
                    d.enter_step_mode()
                else:
                    d.get_float64(VR_COMPLETED_ID)
                    d.get_float64(VR_QUEUE_LENGTH)
        if target > part.clock:
            part.clock = target

    def _mirror_job(self, descriptor: bytes) -> None:
        for o in self.observers:
            self._advance(o, self.clock)
            d = o.driver
            d.enter_event_mode()
            d.set_binary(VR_SUBMIT_JOB, o.job(descriptor))
            d.set_clock(VR_SUBMIT_CLOCK, True)
            d.update_discrete_states()
            d.enter_step_mode()
            o.jobs += 1

    def _mirror_v1(self, job_id: float, demand: float) -> None:
        for o in self.observers:
            self._advance(o, self.clock)
            o.driver.set_float64(VR_SUBMIT_ID, job_id)
            o.driver.set_float64(VR_SUBMIT_DEMAND, demand)
            o.jobs += 1

    @staticmethod
    def _clock_of(state: str) -> float | None:
        parts = state.split()
        try:
            return float(parts[1]) if len(parts) > 1 and parts[0] == "MLPSRS1" else None
        except ValueError:
            return None

    def _after_state(self, clock: float | None) -> None:
        if clock is None:
            return
        self.clock = clock
        for o in self.observers:
            self._advance(o, clock)

    # -- Driver ------------------------------------------------------------------

    def instantiate(self, event_mode_used: bool, env: Mapping[str, str], *, instance_name: str | None = None,
                    visible: bool | None = None, logging_on: bool | None = None,
                    early_return_allowed: bool | None = None) -> None:
        self.v2 = event_mode_used
        try:
            self.primary = self._part(self._spec_primary)
            self.primary.driver.instantiate(event_mode_used, env, instance_name=instance_name, visible=visible,
                                            logging_on=logging_on, early_return_allowed=early_return_allowed)
            for spec in self._spec_observers:
                o = self._part(spec, spec["prefix"])
                self.observers.append(o)
                o.driver.instantiate(event_mode_used, env)
        except Exception as e:
            try:
                self.close()
            except DriverError:
                pass
            if isinstance(e, DriverError):
                raise
            raise DriverError(f"composite: start failed: {type(e).__name__}: {e}") from e

    def enter_initialization_mode(self, start_time: float) -> None:
        for p in self._parts():
            p.driver.enter_initialization_mode(start_time)
            p.clock = start_time
        self.clock = start_time

    def exit_initialization_mode(self) -> None:
        self.primary.driver.exit_initialization_mode()
        for o in self.observers:   # the observers stay in step mode, except during their own calls
            o.driver.exit_initialization_mode()
            if self.v2:
                o.driver.update_discrete_states()
                o.driver.enter_step_mode()

    def enter_event_mode(self) -> None:
        self.primary.driver.enter_event_mode()

    def enter_step_mode(self) -> None:
        self.primary.driver.enter_step_mode()

    def update_discrete_states(self) -> DiscreteUpdate:
        return self.primary.driver.update_discrete_states()

    def do_step(self, current_time: float, step_size: float) -> StepResult:
        self._check_leases()
        r = self.primary.driver.do_step(current_time, step_size)
        self.clock = r.last_successful_time
        return r

    def get_float64(self, vr: int) -> float:
        return self.primary.driver.get_float64(vr)

    def set_float64(self, vr: int, value: float) -> None:
        self.primary.driver.set_float64(vr, value)
        if vr == VR_PROCESSING_RATE:
            for o in self.observers:
                o.driver.set_float64(vr, value)
        elif vr == VR_SUBMIT_ID:
            self._pending_id = value
        elif vr == VR_SUBMIT_DEMAND and self._pending_id is not None:
            self._mirror_v1(self._pending_id, value)
            self._pending_id = None

    def set_binary(self, vr: int, value: bytes) -> None:
        if vr == VR_SUBMIT_JOB:   # each part gets the descriptor it declares (the primary as when alone)
            self.primary.driver.set_binary(vr, self.primary.job(bytes(value)))
            self._pending_job = bytes(value)
        else:
            self.primary.driver.set_binary(vr, value)

    def set_clock(self, vr: int, active: bool) -> None:
        self.primary.driver.set_clock(vr, active)
        if vr == VR_SUBMIT_CLOCK and active and self._pending_job is not None:
            job, self._pending_job = self._pending_job, None
            self._mirror_job(job)

    def get_clock(self, vr: int) -> bool:
        return self.primary.driver.get_clock(vr)

    def get_state_text(self) -> str:
        return self.primary.driver.get_state_text()

    def set_state_text(self, text: str) -> None:
        self.primary.driver.set_state_text(text)
        self._after_state(self._clock_of(text))

    def get_serialized_state(self) -> bytes:
        return self.primary.driver.get_serialized_state()

    def set_serialized_state(self, data: bytes) -> None:
        self.primary.driver.set_serialized_state(data)
        self._after_state(self._clock_of(data.decode("ascii", errors="replace").replace("\0", "").strip()))

    def observables(self) -> dict[str, float]:
        out = dict(self.primary.driver.observables()) if self.primary else {}
        for o in self.observers:
            self._advance(o, self.clock)   # E26: values at the current time (the primary is not touched)
            out.update({f"{o.prefix}.{k}": v for k, v in o.driver.observables().items()})
            out[f"{o.prefix}.mirroredJobs"] = float(o.jobs)
        return out

    def observable_specs(self) -> list[ObservableSpec]:
        specs = list(self.primary.driver.observable_specs()) if self.primary else []
        for o in self.observers:
            specs += [ObservableSpec(f"{o.prefix}.{s.name}", s.unit, s.kind, f"{o.name}: {s.description}")
                      for s in o.driver.observable_specs()]
            specs.append(ObservableSpec(f"{o.prefix}.mirroredJobs", "1", "counter",
                                        f"jobs mirrored to the observer {o.name} (X21)"))
        return specs

    def terminate(self) -> None:
        for p in self._parts():
            p.driver.terminate()

    def close(self) -> None:
        errors = []
        for p in self._parts():
            try:
                p.driver.close()
            except DriverError as e:
                errors.append(str(e))
            finally:
                if p.lease is not None:
                    p.lease.release()
        self.primary, self.observers = None, []
        if errors:
            raise DriverError("composite: closing the parts failed: " + "; ".join(errors))
