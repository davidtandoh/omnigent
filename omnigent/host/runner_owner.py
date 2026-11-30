"""Owner record of the runner a host launched for a session, and its exact end.

The host writes one record per runner it launches. With that record the host
can, even after its own restart, identify the exact runner process, the
terminal tmux servers that runner claimed and the process tree of each of
their panes, stop them or prove them absent, and keep the result. Without a
valid record the host refuses. The orphan sweep records the pane trees of a
terminal it reaps for a recorded runner, so a later stop can still verify them.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

import psutil
from filelock import Timeout
from pydantic import BaseModel, ConfigDict, Field

from omnigent._platform import IS_POSIX
from omnigent.inner._proc import process_create_time, signal_identities, snapshot_identities
from omnigent.inner.terminal import (
    _tmux_reports_target_gone,
    kill_terminal_server,
    terminal_instance_dirs,
)
from omnigent.native.file_lock import PersistentFileLock
from omnigent.native.owner_claim import (
    OwnerClaim,
    ProcessIdentity,
    current_boot_id,
    current_pid_namespace,
    read_owner_claim,
)
from omnigent.native.state_files import read_regular_file, write_state_file

# Wrappers whose native agent runs only inside a runner-owned terminal. Their
# owned native processes are the runner, the tmux servers it claimed and the
# process trees of those servers' panes.
TERMINAL_OWNED_HARNESSES: frozenset[str] = frozenset(
    {"claude-native", "kiro-native", "antigravity-native"}
)
# Wrappers whose native agent is a process group the runner starts and records
# as its own. The Codex app-server leads its own group; the runner records it
# here where it registers it in the Codex process registry. Its TUI terminal
# is a replaceable view and is covered like any other claimed terminal.
PROCESS_GROUP_OWNED_HARNESSES: frozenset[str] = frozenset({"codex-native"})
OWNER_STOP_HARNESSES: frozenset[str] = TERMINAL_OWNED_HARNESSES | PROCESS_GROUP_OWNED_HARNESSES
# OpenCode also keeps a server outside any terminal, but that server shares the
# runner's process group and nothing records it, so OpenCode stays out.

_RECORDS_DIRNAME = "runner-owners"
_RECORD_LIMIT_BYTES = 64 * 1024
_STOP_GRACE_S = 5.0
_KILL_GRACE_S = 5.0
_POLL_INTERVAL_S = 0.05
# A record older than this is dropped once its runner is ended or gone.
_RECORD_RETENTION_S = 30 * 24 * 3600.0
_TMUX_TIMEOUT_S = 10.0
# How long an owner stop waits for an orphan sweep that holds the record.
_LOCK_WAIT_S = 30.0

_logger = logging.getLogger(__name__)

StopRunner = Callable[[psutil.Process], None]


class RunnerOwnerError(ValueError):
    """A named refusal; the message is the refusal category."""


class OwnedProcess(BaseModel):
    """One owned process by PID and the start stamp from ``process_create_time``."""

    model_config = ConfigDict(extra="forbid")

    pid: int
    start_stamp: float


class OwnerStopIncomplete(Exception):
    """Owned processes outlived their stop, so no receipt was written.

    :param surviving: The owned processes still running or unverifiable.
    """

    def __init__(self, surviving: list[OwnedProcess]) -> None:
        self.surviving_pids = sorted(process.pid for process in surviving)
        super().__init__(f"owned processes still running: {self.surviving_pids}")


class OwnerStopUnproven(Exception):
    """The record shows no terminal of the runner, so no receipt was written.

    A runner that closed its own terminal, or a terminal reaped without a
    snapshot, leaves nothing to verify its pane processes against.

    :param runner: ``"stopped"`` or ``"absent"`` for the runner process.
    """

    def __init__(self, runner: Literal["stopped", "absent"]) -> None:
        self.runner = runner
        super().__init__(f"no terminal of the runner is recorded (runner {runner})")


class OwnerEndReceipt(BaseModel):
    """Durable result of ending one runner owner.

    :param result: ``stopped`` when this operation ended a live process;
        ``already_absent`` when every owned process was already gone.
    :param ended_at: Unix seconds at which absence was proven.
    :param runner: What happened to the runner process itself.
    :param terminals_stopped: Claimed tmux servers this operation ended.
    :param terminals_absent: Recorded terminals with no live server left,
        including those the orphan sweep already reaped.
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
    # Owned processes a stop or the orphan sweep snapshotted but has not yet
    # proven absent.
    unverified: list[OwnedProcess] = Field(default_factory=list)
    # Instance directory names of the claimed terminals whose pane trees were
    # snapshotted into ``unverified``.
    terminals: list[str] = Field(default_factory=list)
    # Leaders of the native process groups the runner registered as its own,
    # e.g. its Codex app-server. A leader's PID is also its group id.
    process_groups: list[OwnedProcess] = Field(default_factory=list)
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
            path.with_suffix(".lock").unlink(missing_ok=True)
        except (OSError, ValueError):
            # An unreadable or unverifiable record is kept for diagnosis.
            continue


def _store(directory: Path, record: RunnerOwnerRecord) -> None:
    write_state_file(_record_path(directory, record.runner_id), record.model_dump(mode="json"))


@contextmanager
def _record_lock(directory: Path, runner_id: str, timeout_s: float) -> Iterator[None]:
    """Hold the lock that orders every read-modify-write of one owner record.

    :raises filelock.Timeout: When another process holds it past *timeout_s*.
    """
    lock = PersistentFileLock(
        _record_path(directory, runner_id).with_suffix(".lock"), mode=0o600, thread_local=False
    )
    lock.acquire(timeout=timeout_s)
    try:
        yield
    finally:
        lock.release()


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


def record_owned_process_group(base: Path, runner_id: str, pid: int) -> bool:
    """Record a process group that the runner *runner_id* started as its own.

    The runner calls this for a native process it starts as a group leader,
    such as its Codex app-server, at the point where it registers the process
    for crash cleanup. The owner stop then ends and verifies that exact group.

    :param base: The host's data directory.
    :param runner_id: The calling runner's id.
    :param pid: The live group leader the runner just started.
    :returns: ``False`` when the host holds no open owner record for this
        runner, for example a runner the host did not launch, or on a
        platform without POSIX process groups.
    :raises ValueError: When the process identity cannot be captured.
    :raises filelock.Timeout: When the record stays locked.
    """
    if not IS_POSIX:
        return False
    try:
        directory = _records_dir(base)
    except (OSError, RunnerOwnerError):
        return False
    if not _record_path(directory, runner_id).exists():
        return False
    leader = OwnedProcess(pid=pid, start_stamp=_start_stamp(pid))
    with _record_lock(directory, runner_id, timeout_s=_LOCK_WAIT_S):
        try:
            record = read_runner_owner(base, runner_id)
        except RunnerOwnerError:
            return False
        if record.receipt is not None:
            return False
        if leader not in record.process_groups:
            _store(
                directory,
                record.model_copy(update={"process_groups": [*record.process_groups, leader]}),
            )
    return True


def _process_groups(leaders: list[OwnedProcess]) -> tuple[dict[int, float], dict[int, float]]:
    """Return the live members of the recorded process groups.

    A group's members are owned while its recorded leader still runs. A PID is
    not reused while any process uses it as a group id, so another process at
    the leader's PID means the recorded group is gone. Members whose leader
    has exited cannot be told from a later group at the same id.

    :returns: ``(owned, unverifiable)``, each mapping PID to start stamp.
    """
    owned: dict[int, float] = {}
    unverifiable: dict[int, float] = {}
    for leader in leaders:
        try:
            leader_live = psutil.Process(leader.pid).status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            leader_live = False
        except psutil.Error:
            leader_live = True
        if leader_live and process_create_time(leader.pid) not in (leader.start_stamp, None):
            continue
        target = owned if leader_live else unverifiable
        for process in psutil.process_iter():
            try:
                if os.getpgid(process.pid) != leader.pid:
                    continue
            except OSError:
                continue
            stamp = process_create_time(process.pid)
            if stamp is not None and not _is_zombie(process):
                target[process.pid] = stamp
    return owned, unverifiable


def _is_zombie(process: psutil.Process) -> bool:
    try:
        return process.status() == psutil.STATUS_ZOMBIE
    except psutil.Error:
        return True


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


def _pane_pids(socket_path: Path) -> list[int]:
    """Return the pane process ids of the tmux server on *socket_path*.

    :returns: An empty list only when no server is left on the socket.
    :raises RunnerOwnerError: ``process_pending`` when the panes could not
        be listed.
    """
    if not socket_path.exists():
        return []
    try:
        result = subprocess.run(
            ["tmux", "-S", str(socket_path), "list-panes", "-a", "-F", "#{pane_pid}"],
            check=False,
            capture_output=True,
            timeout=_TMUX_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RunnerOwnerError("process_pending") from exc
    if result.returncode != 0:
        if not socket_path.exists() or _tmux_reports_target_gone(
            result.stderr.decode(errors="replace").strip()
        ):
            return []
        raise RunnerOwnerError("process_pending")
    return [int(line) for line in result.stdout.decode(errors="replace").split() if line.isdigit()]


def _claimed_terminals(owner: ProcessIdentity) -> list[Path]:
    """Return the terminal instance directories claimed by *owner*."""
    claimed = []
    for entry in terminal_instance_dirs():
        claim = read_owner_claim(entry)
        if claim is not None and (claim.pid, claim.pid_ns, claim.boot_id) == (
            owner.pid,
            owner.pid_ns,
            owner.boot_id,
        ):
            claimed.append(entry)
    return claimed


def _pane_trees(terminal: Path) -> dict[int, float]:
    """Snapshot every pane process of *terminal* and all their descendants."""
    identities: dict[int, float] = {}
    for pane_pid in _pane_pids(terminal / "tmux.sock"):
        identities.update(snapshot_identities(pane_pid))
    return identities


def _records_owned_by(directory: Path, claim: OwnerClaim) -> list[RunnerOwnerRecord]:
    """Return the unended records whose runner has the claim's exact PID domain."""
    records = []
    for path in directory.glob("*.json"):
        try:
            record = RunnerOwnerRecord.model_validate_json(
                read_regular_file(path, limit=_RECORD_LIMIT_BYTES)
            )
        except (OSError, ValueError):
            continue
        owner = record.owner
        if record.receipt is None and (owner.pid, owner.pid_ns, owner.boot_id) == (
            claim.pid,
            claim.pid_ns,
            claim.boot_id,
        ):
            records.append(record)
    return records


def reap_owned_terminal(
    base: Path, claim: OwnerClaim, entry: Path, reap: Callable[[], bool | None]
) -> bool | None:
    """Run the orphan sweep's *reap* of *entry*, recording what it owned first.

    When exactly one unended owner record names the claim's runner, the pane
    trees of *entry* are added to that record before *reap* runs, and the
    entries proven gone after it are dropped. A claim without such a record
    is reaped as before.

    :param base: The data directory that holds the owner records.
    :param claim: The terminal's owner claim, whose process is gone.
    :param entry: The terminal instance directory.
    :param reap: Kills the terminal's tmux server and removes *entry*.
    :returns: The result of *reap*, or ``None`` to keep *entry* for a later
        sweep when the record is busy or the panes cannot be snapshotted.
    """
    try:
        directory = _records_dir(base)
    except (OSError, RunnerOwnerError):
        return reap()
    records = _records_owned_by(directory, claim)
    if len(records) != 1:
        if records:
            _logger.warning("terminal %s matches several runner owner records", entry.name)
        return reap()
    runner_id = records[0].runner_id
    try:
        with _record_lock(directory, runner_id, timeout_s=0):
            if not entry.exists():
                return False
            record = read_runner_owner(base, runner_id)
            if record.receipt is not None:
                return reap()
            snapshot = _pane_trees(entry)
            owned = {process.pid: process.start_stamp for process in record.unverified}
            owned.update(snapshot)
            record = record.model_copy(
                update={
                    "unverified": _owned_list(owned),
                    "terminals": sorted({*record.terminals, entry.name}),
                }
            )
            _store(directory, record)
            killed = reap()
            gone = snapshot.keys() - _surviving(snapshot).keys()
            remaining = {pid: stamp for pid, stamp in owned.items() if pid not in gone}
            _store(directory, record.model_copy(update={"unverified": _owned_list(remaining)}))
            return killed
    except (Timeout, OSError, ValueError, psutil.Error):
        _logger.warning("could not record terminal %s for its runner owner", entry.name)
        return None


def _surviving(owned: dict[int, float]) -> dict[int, float]:
    """Return the owned processes not proven gone.

    A missing PID, an unreaped exit, or a PID now held by a process with
    another start stamp proves an owned process gone. A process that cannot
    be inspected is not proven gone.
    """
    surviving: dict[int, float] = {}
    for pid, start_stamp in owned.items():
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                continue
        except psutil.NoSuchProcess:
            continue
        except psutil.Error:
            surviving[pid] = start_stamp
            continue
        stamp = process_create_time(pid)
        if stamp == start_stamp or (stamp is None and psutil.pid_exists(pid)):
            surviving[pid] = start_stamp
    return surviving


def _wait_owned_gone(owned: dict[int, float], timeout_s: float) -> dict[int, float]:
    """Wait until every owned process is gone; return those still running."""
    deadline = time.monotonic() + timeout_s
    while True:
        surviving = _surviving(owned)
        if not surviving or time.monotonic() >= deadline:
            return surviving
        time.sleep(_POLL_INTERVAL_S)


def _end_owned_processes(owned: dict[int, float]) -> dict[int, float]:
    """Terminate, then kill, the owned processes still running; return survivors.

    Only a process whose current start stamp matches its snapshot is signalled.
    """
    surviving = _surviving(owned)
    for force, grace_s in ((False, _STOP_GRACE_S), (True, _KILL_GRACE_S)):
        if not surviving:
            break
        signal_identities(surviving, force=force)
        surviving = _wait_owned_gone(surviving, grace_s)
    return surviving


def _end_terminal_servers(terminals: list[Path], pane_trees: dict[Path, dict[int, float]]) -> int:
    """Kill each claimed tmux server and drop its instance directory.

    :returns: How many claimed terminals had a live server or pane process.
    :raises RuntimeError: When a server could not be confirmed gone. Its
        instance directory is kept.
    """
    live = 0
    for entry in terminals:
        killed = kill_terminal_server(entry / "tmux.sock")
        if killed is None:
            raise RuntimeError(f"terminal server {entry.name} could not be ended")
        shutil.rmtree(entry, ignore_errors=True)
        _logger.warning(
            "ended terminal instance dir %s of runner owner (tmux server %s)",
            entry.name,
            "killed" if killed else "already gone",
        )
        if killed or pane_trees[entry]:
            live += 1
    return live


def end_runner_owner(
    base: Path,
    record: RunnerOwnerRecord,
    *,
    stop_runner: StopRunner = stop_exact_process,
) -> OwnerEndReceipt:
    """Stop, or prove absent, every native process *record* owns.

    The owned processes are the recorded runner, the terminal tmux servers
    that runner claimed, and every pane process of those servers with all of
    its descendants, snapshotted by PID and start stamp before anything is
    stopped. The orphan sweep records the same snapshot for a terminal it
    reaps first. The snapshot is kept in the record until each of its
    processes is proven gone, so a reparented descendant is still checked on
    a repeated request. A stored receipt is returned unchanged, so a repeated
    request signals nothing.

    :param base: The host's data directory.
    :param record: A record already checked against the caller's exact scope.
    :param stop_runner: Stops the live runner process; the host passes its own
        stop for a runner it still tracks.
    :returns: The stored receipt.
    :raises RunnerOwnerError: ``unsupported_harness``, ``unavailable_probe``,
        ``record_mismatch``, ``owner_busy`` or ``process_pending``, the last
        also when a claimed server's panes cannot be listed. No receipt is
        written on a refusal. Nothing is signalled before the panes are
        listed, but ``process_pending`` can follow a partial stop.
    :raises OwnerStopIncomplete: When a snapshotted process outlived its stop.
        No receipt is written.
    :raises OwnerStopUnproven: When the record holds no terminal of the
        runner. The live runner is still stopped; no receipt is written.
    """
    if record.receipt is not None:
        return record.receipt
    if record.harness not in OWNER_STOP_HARNESSES or (
        not IS_POSIX and record.harness in PROCESS_GROUP_OWNED_HARNESSES
    ):
        raise RunnerOwnerError("unsupported_harness")
    directory = _records_dir(base)
    try:
        with _record_lock(directory, record.runner_id, timeout_s=_LOCK_WAIT_S):
            return _end_locked(base, directory, record, stop_runner)
    except Timeout as exc:
        raise RunnerOwnerError("owner_busy") from exc


def _end_locked(
    base: Path, directory: Path, record: RunnerOwnerRecord, stop_runner: StopRunner
) -> OwnerEndReceipt:
    """Run :func:`end_runner_owner` while holding the record's lock."""
    stored = read_runner_owner(base, record.runner_id)
    if stored.receipt is not None:
        return stored.receipt
    process = _live_owner(record)
    terminals = _claimed_terminals(record.owner)
    pane_trees = {entry: _pane_trees(entry) for entry in terminals}
    owned = {entry.pid: entry.start_stamp for entry in (*stored.unverified, *record.unverified)}
    for tree in pane_trees.values():
        owned.update(tree)
    group_members, _ = _process_groups(stored.process_groups)
    owned.update(group_members)
    recorded = sorted({*stored.terminals, *record.terminals, *(entry.name for entry in terminals)})
    record = record.model_copy(
        update={
            "unverified": _owned_list(owned),
            "terminals": recorded,
            "process_groups": stored.process_groups,
        }
    )
    _store(directory, record)
    runner: Literal["stopped", "absent"] = "absent"
    if process is not None:
        stop_runner(process)
        if _live_owner(record) is not None:
            raise RunnerOwnerError("process_pending")
        runner = "stopped"
    try:
        terminals_stopped = _end_terminal_servers(terminals, pane_trees)
    except RuntimeError as exc:
        raise RunnerOwnerError("process_pending") from exc
    processes_live = bool(_surviving(owned))
    surviving = _end_owned_processes(owned)
    _store(directory, record.model_copy(update={"unverified": _owned_list(surviving)}))
    # Group members whose leader already exited are never signalled: they
    # cannot be told from a later group at the same id.
    _, unverifiable = _process_groups(stored.process_groups)
    if surviving or unverifiable:
        raise OwnerStopIncomplete(_owned_list({**unverifiable, **surviving}))
    if not recorded and not stored.process_groups:
        raise OwnerStopUnproven(runner)
    stopped = runner == "stopped" or terminals_stopped or processes_live
    receipt = OwnerEndReceipt(
        result="stopped" if stopped else "already_absent",
        ended_at=int(time.time()),
        runner=runner,
        terminals_stopped=terminals_stopped,
        terminals_absent=len(recorded) - terminals_stopped,
    )
    _store(directory, record.model_copy(update={"unverified": [], "receipt": receipt}))
    return receipt


def _owned_list(owned: dict[int, float]) -> list[OwnedProcess]:
    return [OwnedProcess(pid=pid, start_stamp=stamp) for pid, stamp in sorted(owned.items())]


__all__ = [
    "OWNER_STOP_HARNESSES",
    "PROCESS_GROUP_OWNED_HARNESSES",
    "TERMINAL_OWNED_HARNESSES",
    "OwnedProcess",
    "OwnerEndReceipt",
    "OwnerStopIncomplete",
    "OwnerStopUnproven",
    "RunnerOwnerError",
    "RunnerOwnerRecord",
    "StopRunner",
    "end_runner_owner",
    "read_runner_owner",
    "reap_owned_terminal",
    "record_owned_process_group",
    "stop_exact_process",
    "write_runner_owner",
]
