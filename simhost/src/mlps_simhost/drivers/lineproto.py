"""Driver for child processes speaking the MLPS line protocol (D31/D33/D35).

The C shim ``MlpsLauncher`` speaks the same protocol with the Java children
(SlingshotRs, RenodeRs, Gem5Rs, DramsysRs):

    -> SET <vr> <value>         <- OK
    -> GET <vr>                 <- VAL <value>
    -> STEP <t> <h>             <- STEP <early:0|1> <time>
    -> INITMODE <starttime>     <- OK
    -> EXITINIT                 <- OK
    -> TERM                     <- OK
    -> GETSTATE                 <- STATE <text>
    -> SETSTATE <text>          <- OK
    -> EVMODE / STEPMODE        <- OK
    -> SETCLK <vr> <0|1>        <- OK
    -> GETCLK <vr>              <- VAL <0|1>
    -> SETBIN <vr> <hexbytes>   <- OK
    -> UPDDS                    <- UPDDS <needUpd:0|1> <nextDef:0|1> <nextTime>
    -> OBS                      <- OBS <JSON object name -> number>        (E26)
    -> OBSSPEC                  <- OBSSPEC <JSON list {name, unit, kind, description}>  (E26)

``OBS``/``OBSSPEC`` are optional: a child without them answers ``ERR`` and
then has no additional observables. NaN and Infinity are allowed as numbers
(``NaN``, ``Infinity``, ``-Infinity``).

After starting, the child announces itself with ``READY``. The driver replaces
the C shim: same lines, same order, just without the FMU wrapper.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from typing import Mapping, Sequence

from .base import DiscreteUpdate, Driver, DriverError, ObservableSpec, StepResult

LOG = logging.getLogger("mlps_simhost.lineproto")


def _num(x: float) -> str:
    # Like the children themselves (String.format("%.17g")): lossless.
    return format(x, ".17g")


class LineProtocolDriver(Driver):
    kind = "lineproto"

    def __init__(self, command: Sequence[str], cwd: str | None = None,
                 startup_timeout_s: float = 120.0) -> None:
        self._command = list(command)
        self._cwd = cwd
        self._timeout = startup_timeout_s
        self._proc: subprocess.Popen[str] | None = None
        self._event_mode_used = False
        self._lock = threading.Lock()
        self._obs_supported: bool | None = None   # None = not asked yet
        self._obs_warned = False
        self._specs: list[ObservableSpec] | None = None

    # Transport -----------------------------------------------------------

    def _send(self, line: str) -> str:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise DriverError("child process is not running")
        with self._lock:
            try:
                self._proc.stdin.write(line + "\n")
                self._proc.stdin.flush()
                reply = self._proc.stdout.readline()
            except (BrokenPipeError, OSError) as e:
                raise DriverError(f"child process unreachable at '{line}': {e}") from e
        if not reply:
            raise DriverError(f"child process ended at '{line}' (exit {self._proc.poll()})")
        reply = reply.rstrip("\r\n")
        if reply == "ERR" or reply.startswith("ERR "):
            raise DriverError(f"child reports an error on '{line}': {reply}")
        return reply

    def _ok(self, line: str) -> None:
        reply = self._send(line)
        if reply != "OK":
            raise DriverError(f"expected OK on '{line}', got '{reply}'")

    def _val(self, line: str) -> float:
        reply = self._send(line)
        parts = reply.split()
        if len(parts) != 2 or parts[0] != "VAL":
            raise DriverError(f"expected VAL on '{line}', got '{reply}'")
        return float(parts[1])

    # Lifecycle -----------------------------------------------------------

    def instantiate(self, event_mode_used: bool, env: Mapping[str, str], *, instance_name: str | None = None,
                    visible: bool | None = None, logging_on: bool | None = None,
                    early_return_allowed: bool | None = None) -> None:
        full_env = dict(os.environ)
        full_env.update(env)
        self._event_mode_used = event_mode_used
        self._proc = subprocess.Popen(
            self._command, cwd=self._cwd, env=full_env, text=True, bufsize=1,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None)
        assert self._proc.stdout is not None
        first = self._proc.stdout.readline().rstrip("\r\n")
        if first != "READY":
            raise DriverError(f"child did not announce itself with READY but with '{first}'")

    def enter_initialization_mode(self, start_time: float) -> None:
        self._ok(f"INITMODE {_num(start_time)}")

    def exit_initialization_mode(self) -> None:
        self._ok("EXITINIT")

    def process_ids(self) -> list[int] | None:
        """X22: the child process (its descendants - Renode, a harness - are found from it); empty if
        it has ended."""
        proc = self._proc
        return [proc.pid] if proc is not None and proc.poll() is None else []

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.poll() is None:
                self._send("TERM")
        except DriverError:
            pass
        finally:
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None

    # Modes ---------------------------------------------------------------

    def enter_event_mode(self) -> None:
        self._ok("EVMODE")

    def enter_step_mode(self) -> None:
        self._ok("STEPMODE")

    def update_discrete_states(self) -> DiscreteUpdate:
        parts = self._send("UPDDS").split()
        if len(parts) != 4 or parts[0] != "UPDDS":
            raise DriverError(f"unexpected UPDDS reply: {parts}")
        return DiscreteUpdate(parts[1] == "1", False, parts[2] == "1", float(parts[3]))

    def do_step(self, current_time: float, step_size: float) -> StepResult:
        parts = self._send(f"STEP {_num(current_time)} {_num(step_size)}").split()
        if len(parts) != 3 or parts[0] != "STEP":
            raise DriverError(f"unexpected STEP reply: {parts}")
        early = parts[1] == "1"
        # Like MlpsLauncher: eventHandlingNeeded only when event mode is used.
        return StepResult(self._event_mode_used and early, False, early, float(parts[2]))

    # Variables -----------------------------------------------------------

    def get_float64(self, vr: int) -> float:
        return self._val(f"GET {vr}")

    def set_float64(self, vr: int, value: float) -> None:
        self._ok(f"SET {vr} {_num(value)}")

    def set_binary(self, vr: int, value: bytes) -> None:
        self._ok(f"SETBIN {vr} {value.hex()}")

    def set_clock(self, vr: int, active: bool) -> None:
        self._ok(f"SETCLK {vr} {1 if active else 0}")

    def get_clock(self, vr: int) -> bool:
        return self._val(f"GETCLK {vr}") != 0.0

    # State ---------------------------------------------------------------

    def get_state_text(self) -> str:
        reply = self._send("GETSTATE")
        if not reply.startswith("STATE "):
            raise DriverError(f"expected STATE, got '{reply}'")
        return reply[len("STATE "):].strip()

    def set_state_text(self, text: str) -> None:
        self._ok(f"SETSTATE {text}")

    # E26: observables --------------------------------------------------------

    def _json_reply(self, command: str) -> object | None:
        """Reply ``<command> <JSON>``; None if the child does not know the command
        or could not answer it this time.

        Children answer an unknown command the same way as an exception, with
        ``ERR``. The history tells them apart: if OBS/OBSSPEC never got an answer,
        the child does not know the extension (switched off for good); if it has
        answered before, the ERR was an error of this request.
        """
        if self._obs_supported is False or self._proc is None:
            return None
        try:
            reply = self._send(command)
        except DriverError as e:
            if self._proc is not None and self._proc.poll() is None:
                if self._obs_supported is None:
                    self._obs_supported = False   # ERR: child without the extension
                elif not self._obs_warned:
                    self._obs_warned = True
                    LOG.warning("%s: %s - no observables for this sample", command, e)
                return None
            raise
        head, _, body = reply.partition(" ")
        if head != command:
            raise DriverError(f"expected {command} on '{command}', got '{reply[:80]}'")
        self._obs_supported = True
        return json.loads(body or "null")

    def observables(self) -> dict[str, float]:
        data = self._json_reply("OBS")
        if not isinstance(data, dict):
            return {}
        return {str(k): float(v) for k, v in data.items()}

    def observable_specs(self) -> list[ObservableSpec]:
        if self._specs is None:
            data = self._json_reply("OBSSPEC")
            if data is None:
                return []
            self._specs = [ObservableSpec.from_dict(d) for d in data] if isinstance(data, list) else []
        return list(self._specs)
