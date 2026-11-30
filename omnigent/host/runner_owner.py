"""Owner record of the runner a host launched for a session, and its exact end.

The host writes one record per runner it launches. With that record the host
can, even after its own restart, identify the exact runner process and the
terminal tmux servers that runner claimed, stop them or prove them absent, and
keep the result. Without a valid record the host refuses.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shutil
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import psutil
from pydantic import BaseModel, ConfigDict, Field

from omnigent._platform import IS_POSIX
from omnigent.inner._proc import process_create_time
from omnigent.inner.terminal import kill_terminal_server, terminal_instance_dirs
from omnigent.native.owner_claim import (
    ProcessIdentity,
    current_boot_id,
    current_pid_namespace,
    read_owner_claim,
)
from omnigent.native.state_files import read_regular_file, write_state_file

# Wrappers whose native agent runs only inside a runner-owned terminal. Their
# owned native processes are the runner and the tmux servers it claimed. Codex
# and OpenCode also keep an app-server outside any terminal, so they stay out
# until that process has its own owner contract here.
TERMINAL_OWNED_HARNESSES: frozenset[str] = frozenset(
    {"claude-native", "kiro-native", "antigravity-native"}
)

_RECORDS_DIRNAME = "runner-owners"
_RECORD_LIMIT_BYTES = 64 * 1024
_STOP_GRACE_S = 5.0
_KILL_GRACE_S = 5.0
_POLL_INTERVAL_S = 0.05
# A record older than this is dropped once its runner is ended or gone.
_RECORD_RETENTION_S = 30 * 24 * 3600.0
_TMUX_TIMEOUT_S = 10.0
# How long a pane process may take to exit once its tmux server is killed.
_PANE_EXIT_GRACE_S = 5.0

_logger = logging.getLogger(__name__)

StopRunner = Callable[[psutil.Process], None]


class RunnerOwnerError(ValueError):
    """A named refusal; the message is the refusal category."""


class OwnerEndReceipt(BaseModel):
    """Durable result of ending one runner owner.

    :param result: ``stopped`` when this operation ended a live process;
        ``already_absent`` when every owned process was already gone.
    :param ended_at: Unix seconds at which absence was proven.
    :param runner: What happened to the runner process itself.
    :param terminals_stopped: Claimed tmux servers this operation ended.
    :param terminals_absent: Claimed terminal directories with no live server.
    """

    model_config = ConfigDict(extra="forbid")

    result: Literal["stopped", "already_absent"]
    ended_at: int
    runner: Literal["stopped", "absent"]
    terminals_stopped: int = Field(ge=0)
    terminals_absent: int = Field(ge=0)


class RunnerOwnerRecord(BaseModel):
    """The exact runner process a host launched for one session."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    session_id: str
    runner_id: str
    host_id: str
    endpoint: str
    harness: str | None
    owner: ProcessIdentity
    # Start stamp from ``process_create_time``: boot-relative where the platform
    # offers one, so a stepped wall clock does not change it.
    owner_start_stamp: float
    launched_at: int
    receipt: OwnerEndReceipt | None = None


def _records_dir(base: Path, *, create: bool = False) -> Path:
    """Return the private record directory, refusing one this user does not own."""
    directory = base.resolve() / _RECORDS_DIRNAME
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        IS_POSIX and (info.st_uid != os.getuid() or info.st_mode & 0o077)
    ):
        raise RunnerOwnerError("ownership_unknown")
    return directory


def _record_path(directory: Path, runner_id: str) -> Path:
    return directory / f"{hashlib.sha256(runner_id.encode()).hexdigest()}.json"


def write_runner_owner(
    base: Path,
    *,
    session_id: str,
    runner_id: str,
    host_id: str,
    endpoint: str,
    harness: str | None,
    pid: int,
) -> RunnerOwnerRecord:
    """Record the live process *pid* as the runner launched for *session_id*.

    :param base: The host's data directory.
    :param harness: Canonical harness of the session, e.g. ``"claude-native"``.
    :param pid: The runner process the host just spawned.
    :returns: The stored record. A record for the same runner id is replaced.
    :raises ValueError: When the process identity cannot be captured.
    :raises OSError: When the record cannot be written.
    """
    record = RunnerOwnerRecord(
        session_id=session_id,
        runner_id=runner_id,
        host_id=host_id,
        endpoint=endpoint,
        harness=harness,
        owner=ProcessIdentity.capture(pid),
        owner_start_stamp=_start_stamp(pid),
        launched_at=int(time.time()),
    )
    directory = _records_dir(base, create=True)
    _prune_old_records(directory)
    _store(directory, record)
    return record


def _prune_old_records(directory: Path) -> None:
    """Drop records past the retention age whose runner is ended or gone."""
    cutoff = time.time() - _RECORD_RETENTION_S
    for path in directory.glob("*.json"):
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            record = RunnerOwnerRecord.model_validate_json(
                read_regular_file(path, limit=_RECORD_LIMIT_BYTES)
            )
            if record.receipt is None and _live_owner(record) is not None:
                continue
            path.unlink()
        except (OSError, ValueError):
            # An unreadable or unverifiable record is kept for diagnosis.
            continue


def _store(directory: Path, record: RunnerOwnerRecord) -> None:
    write_state_file(_record_path(directory, record.runner_id), record.model_dump(mode="json"))


def read_runner_owner(base: Path, runner_id: str) -> RunnerOwnerRecord:
    """Return the owner record for *runner_id*.

    :raises RunnerOwnerError: ``ownership_unknown`` when the host holds no
        valid record for this runner.
    """
    try:
        path = _record_path(_records_dir(base), runner_id)
        record = RunnerOwnerRecord.model_validate_json(
            read_regular_file(path, limit=_RECORD_LIMIT_BYTES)
        )
    except (OSError, ValueError) as exc:
        raise RunnerOwnerError("ownership_unknown") from exc
    if record.runner_id != runner_id:
        raise RunnerOwnerError("ownership_unknown")
    return record


def _start_stamp(pid: int) -> float:
    stamp = process_create_time(pid)
    if stamp is None:
        raise ValueError("process_pending")
    return stamp


def _live_owner(record: RunnerOwnerRecord) -> psutil.Process | None:
    """Return the recorded runner process while it runs, or ``None`` once it is gone.

    Only a missing process, or an exited one not yet reaped, proves the runner
    gone. A live process at the recorded PID with another start stamp is a
    reused PID or a moved clock; neither can be told apart, so it refuses.

    :raises RunnerOwnerError: ``unavailable_probe`` when the PID belongs to
        another PID namespace or boot, or the process cannot be inspected;
        ``record_mismatch`` when a different live process holds the PID.
    """
    owner = record.owner
    if owner.pid_ns != current_pid_namespace() or owner.boot_id != current_boot_id():
        raise RunnerOwnerError("unavailable_probe")
    try:
        process = psutil.Process(owner.pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
    except psutil.NoSuchProcess:
        return None
    except psutil.Error as exc:
        raise RunnerOwnerError("unavailable_probe") from exc
    stamp = process_create_time(owner.pid)
    if stamp is None:
        # It exited between the two probes, or it cannot be inspected.
        if psutil.pid_exists(owner.pid):
            raise RunnerOwnerError("unavailable_probe")
        return None
    if stamp != record.owner_start_stamp:
        raise RunnerOwnerError("record_mismatch")
    return process


def _wait_gone(process: psutil.Process, timeout_s: float) -> bool:
    """Wait until *process* stops running; an unreaped exit counts as stopped."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_INTERVAL_S)


def stop_exact_process(process: psutil.Process) -> None:
    """Terminate one exact process: SIGTERM, a bounded wait, then SIGKILL.

    ``psutil`` refuses to signal a PID that another process has since taken.
    """
    for signal_process, grace_s in (
        (process.terminate, _STOP_GRACE_S),
        (process.kill, _KILL_GRACE_S),
    ):
        try:
            signal_process()
        except psutil.NoSuchProcess:
            return
        if _wait_gone(process, grace_s):
            return


@dataclass(frozen=True)
class OwnedTerminalsEnded:
    """Terminal instances ended for one exited owner process.

    :param stopped: Instances whose tmux server or pane process was still live.
    :param absent: Instances that had no live server left.
    """

    stopped: int
    absent: int


def _pane_processes(socket_path: Path) -> list[psutil.Process]:
    """Return the pane processes of the tmux server on *socket_path*, if any."""
    try:
        result = subprocess.run(
            ["tmux", "-S", str(socket_path), "list-panes", "-a", "-F", "#{pane_pid}"],
            check=False,
            capture_output=True,
            timeout=_TMUX_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    processes = []
    for line in result.stdout.decode(errors="replace").split() if result.returncode == 0 else []:
        with contextlib.suppress(ValueError, psutil.Error):
            processes.append(psutil.Process(int(line)))
    return processes


def end_terminals_of_gone_owner(owner: ProcessIdentity) -> OwnedTerminalsEnded:
    """
    End every terminal tmux server that one exited owner process claimed.

    The caller has proven that no live process holds the owner's PID. Every
    claim naming that PID in this boot and PID namespace then has a dead
    owner, which is the condition the orphan sweep also acts on.

    :param owner: Identity of the exited owner, e.g. a stopped runner.
    :returns: Counts of the instances ended.
    :raises RuntimeError: When a server or pane process could not be
        confirmed gone. Its instance directory is kept.
    """
    stopped = absent = 0
    for entry in terminal_instance_dirs():
        claim = read_owner_claim(entry)
        if claim is None or (claim.pid, claim.pid_ns, claim.boot_id) != (
            owner.pid,
            owner.pid_ns,
            owner.boot_id,
        ):
            continue
        socket_path = entry / "tmux.sock"
        panes = _pane_processes(socket_path) if socket_path.exists() else []
        killed = kill_terminal_server(socket_path)
        if killed is None:
            raise RuntimeError(f"terminal server {entry.name} could not be ended")
        _, alive = psutil.wait_procs(panes, timeout=_PANE_EXIT_GRACE_S)
        for process in alive:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.kill()
        if alive and psutil.wait_procs(alive, timeout=_PANE_EXIT_GRACE_S)[1]:
            raise RuntimeError(f"terminal pane process of {entry.name} is still running")
        shutil.rmtree(entry, ignore_errors=True)
        _logger.warning(
            "ended terminal instance dir %s of exited owner pid %s (tmux server %s)",
            entry.name,
            owner.pid,
            "killed" if killed else "already gone",
        )
        if killed or panes:
            stopped += 1
        else:
            absent += 1
    return OwnedTerminalsEnded(stopped=stopped, absent=absent)


def end_runner_owner(
    base: Path,
    record: RunnerOwnerRecord,
    *,
    stop_runner: StopRunner = stop_exact_process,
) -> OwnerEndReceipt:
    """Stop, or prove absent, every native process *record* owns.

    The owned processes are the recorded runner and the terminal tmux servers
    that runner claimed. A stored receipt is returned unchanged, so a repeated
    request signals nothing.

    :param base: The host's data directory.
    :param record: A record already checked against the caller's exact scope.
    :param stop_runner: Stops the live runner process; the host passes its own
        stop for a runner it still tracks.
    :returns: The stored receipt.
    :raises RunnerOwnerError: ``unsupported_harness``, ``unavailable_probe``,
        ``record_mismatch`` or ``process_pending``. No receipt is written on
        a refusal.
    """
    if record.receipt is not None:
        return record.receipt
    if record.harness not in TERMINAL_OWNED_HARNESSES:
        raise RunnerOwnerError("unsupported_harness")
    runner: Literal["stopped", "absent"] = "absent"
    process = _live_owner(record)
    if process is not None:
        stop_runner(process)
        if _live_owner(record) is not None:
            raise RunnerOwnerError("process_pending")
        runner = "stopped"
    try:
        terminals = end_terminals_of_gone_owner(record.owner)
    except RuntimeError as exc:
        raise RunnerOwnerError("process_pending") from exc
    receipt = OwnerEndReceipt(
        result="stopped" if runner == "stopped" or terminals.stopped else "already_absent",
        ended_at=int(time.time()),
        runner=runner,
        terminals_stopped=terminals.stopped,
        terminals_absent=terminals.absent,
    )
    _store(_records_dir(base), record.model_copy(update={"receipt": receipt}))
    return receipt


__all__ = [
    "TERMINAL_OWNED_HARNESSES",
    "OwnerEndReceipt",
    "RunnerOwnerError",
    "RunnerOwnerRecord",
    "StopRunner",
    "end_runner_owner",
    "read_runner_owner",
    "stop_exact_process",
    "write_runner_owner",
]
