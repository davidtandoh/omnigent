"""The host ends exactly the runner it recorded for a session, or refuses."""

from __future__ import annotations

import contextlib
import functools
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import psutil
import pytest

import omnigent.inner.terminal as terminal_mod
from omnigent.host import runner_owner
from omnigent.host.runner_owner import (
    OwnedProcess,
    OwnerStopIncomplete,
    OwnerStopUnproven,
    RunnerOwnerError,
    RunnerOwnerRecord,
    end_runner_owner,
    read_runner_owner,
    record_owned_process_group,
    write_runner_owner,
)
from omnigent.inner import _proc
from omnigent.inner._proc import process_create_time
from omnigent.native import owner_claim
from tests._helpers.polling import poll_until

_SESSION_ID = "conv_stop_proof"
_RUNNER_ID = "runner_token_0123456789abcdef0123456789abcdef"
_HOST_ID = "host_owner_test"
_ENDPOINT = "http://localhost:8000"


@pytest.fixture
def fake_runner() -> Iterator[subprocess.Popen[bytes]]:
    """A real child process standing in for a session's runner."""
    proc = subprocess.Popen(["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


@pytest.fixture
def terminals_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty terminal-instance root, so no real terminal is ever in scope."""
    root = tmp_path / "terminals"
    root.mkdir()
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: root)
    return root


def _record(base: Path, pid: int, *, harness: str | None = "claude-native") -> RunnerOwnerRecord:
    return write_runner_owner(
        base,
        session_id=_SESSION_ID,
        runner_id=_RUNNER_ID,
        host_id=_HOST_ID,
        endpoint=_ENDPOINT,
        harness=harness,
        pid=pid,
    )


def _reap_then_stop(proc: subprocess.Popen[bytes]) -> runner_owner.StopRunner:
    """Stop the fake runner as the host stops its own child, reaping the exit."""

    def stop(process: psutil.Process) -> None:
        assert process.pid == proc.pid
        proc.terminate()
        proc.wait(timeout=5)

    return stop


def _exited(pid: int) -> bool:
    """Whether *pid* stopped running; its parent may not have reaped it yet."""
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _claim_terminal(root: Path, name: str, owner: owner_claim.ProcessIdentity) -> Path:
    """Create a terminal instance dir claimed by *owner*, with a tmux socket path."""
    directory = root / f"omnigent-terminal-{name}"
    directory.mkdir()
    lines = [str(owner.pid), f"pid_ns={owner.pid_ns}"]
    if owner.boot_id is not None:
        lines.append(f"boot={owner.boot_id}")
    (directory / owner_claim.OWNER_PID_FILENAME).write_text("\n".join(lines) + "\n")
    (directory / "tmux.sock").touch()
    return directory


@pytest.fixture
def pane_tree() -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """A real pane process with one background child, as a native CLI leaves one."""
    root = subprocess.Popen(
        ["sh", "-c", "sleep 600 >/dev/null 2>&1 & echo $!; wait"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert root.stdout is not None
    child = int(root.stdout.readline())
    try:
        yield root, child
    finally:
        for pid in (root.pid, child):
            if psutil.pid_exists(pid) and not _exited(pid):
                os.kill(pid, 9)
        root.wait(timeout=5)


def _tmux_with_pane(
    pane: subprocess.Popen[bytes], *, pane_exits: bool
) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    """Fake tmux whose one server lists *pane*; *pane_exits* models its SIGHUP exit."""

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if argv[3] == "list-panes":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{pane.pid}\n".encode())
        assert argv[3] == "kill-server"
        if pane_exits:
            pane.kill()
            pane.wait(timeout=5)
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    return run


def _tmux_without_panes(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
    """Fake tmux whose server has no pane left and ends on ``kill-server``."""
    assert argv[3] in ("list-panes", "kill-server")
    return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")


def _tmux_server_gone(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
    """Fake tmux that reports no server on the socket."""
    stderr = b"no server running on " + argv[2].encode()
    return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=stderr)


def test_owner_record_round_trips_privately(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes]
) -> None:
    written = _record(tmp_path, fake_runner.pid)

    loaded = read_runner_owner(tmp_path, _RUNNER_ID)

    assert loaded == written
    assert (loaded.session_id, loaded.host_id, loaded.endpoint) == (
        _SESSION_ID,
        _HOST_ID,
        _ENDPOINT,
    )
    assert loaded.owner.pid == fake_runner.pid
    assert loaded.owner_start_stamp == process_create_time(fake_runner.pid)
    assert loaded.receipt is None
    records = tmp_path / "runner-owners"
    assert records.stat().st_mode & 0o077 == 0
    assert all(path.stat().st_mode & 0o077 == 0 for path in records.iterdir())


def test_old_records_are_pruned_unless_their_runner_still_runs(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes]
) -> None:
    """Records do not accumulate forever, and a live runner never loses its record."""
    gone = subprocess.Popen(["true"])
    gone.wait(timeout=5)
    live = write_runner_owner(
        tmp_path,
        session_id="conv_live",
        runner_id="runner_live",
        host_id=_HOST_ID,
        endpoint=_ENDPOINT,
        harness="claude-native",
        pid=fake_runner.pid,
    )
    exited = live.model_copy(
        update={
            "runner_id": "runner_exited",
            "owner": live.owner.__class__(
                pid=gone.pid,
                started_at=live.owner.started_at,
                pid_ns=live.owner.pid_ns,
                boot_id=live.owner.boot_id,
            ),
        }
    )
    recent = exited.model_copy(update={"runner_id": "runner_recent"})
    records = tmp_path / "runner-owners"
    for record in (exited, recent):
        runner_owner._store(records, record)
    old = time.time() - 31 * 24 * 3600
    for runner_id in ("runner_live", "runner_exited"):
        os.utime(runner_owner._record_path(records, runner_id), (old, old))

    # The next launch on this host prunes.
    _record(tmp_path, fake_runner.pid)

    assert read_runner_owner(tmp_path, "runner_live") == live
    assert read_runner_owner(tmp_path, "runner_recent") == recent
    with pytest.raises(RunnerOwnerError, match=r"^ownership_unknown$"):
        read_runner_owner(tmp_path, "runner_exited")


@pytest.mark.parametrize("content", [None, "", "{}", "not json", '{"schema_version": 2}'])
def test_missing_or_invalid_owner_record_is_unknown_ownership(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes], content: str | None
) -> None:
    """Without a valid record the host cannot say which process it owns."""
    if content is not None:
        _record(tmp_path, fake_runner.pid)
        (path,) = (tmp_path / "runner-owners").iterdir()
        path.write_text(content)

    with pytest.raises(RunnerOwnerError, match=r"^ownership_unknown$"):
        read_runner_owner(tmp_path, _RUNNER_ID)


def test_live_runner_is_stopped_and_the_receipt_is_kept(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record(tmp_path, fake_runner.pid)
    _claim_terminal(terminals_root, "live", record.owner)
    monkeypatch.setattr(subprocess, "run", _tmux_without_panes)
    before = int(time.time())

    receipt = end_runner_owner(tmp_path, record, stop_runner=_reap_then_stop(fake_runner))

    assert fake_runner.poll() is not None
    assert receipt.result == "stopped"
    assert receipt.runner == "stopped"
    assert (receipt.terminals_stopped, receipt.terminals_absent) == (1, 0)
    assert before <= receipt.ended_at <= int(time.time())
    # The result is durable: a repeated request returns it without stopping anything.
    stored = read_runner_owner(tmp_path, _RUNNER_ID)
    assert stored.receipt == receipt

    def never_stop(process: psutil.Process) -> None:
        raise AssertionError(f"an ended owner must not be stopped again: {process.pid}")

    assert end_runner_owner(tmp_path, stored, stop_runner=never_stop) == receipt


def test_default_stop_ends_an_untracked_runner(
    tmp_path: Path, terminals_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runner the host no longer tracks is still stopped by its exact identity."""
    # A grandchild of the test, so no test-owned handle has to reap it.
    launcher = subprocess.run(
        ["sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"],
        check=True,
        capture_output=True,
        text=True,
    )
    pid = int(launcher.stdout.strip())
    try:
        record = _record(tmp_path, pid)
        _claim_terminal(terminals_root, "untracked", record.owner)
        monkeypatch.setattr(subprocess, "run", _tmux_without_panes)

        receipt = end_runner_owner(tmp_path, record)

        assert receipt.result == "stopped"
        assert _exited(pid)
    finally:
        if psutil.pid_exists(pid):
            os.kill(pid, 9)


def test_terminal_gone_without_a_snapshot_is_unproven(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes], terminals_root: Path
) -> None:
    """
    A runner with no terminal on record proves nothing about its pane processes.

    Its terminal was closed by the runner itself, or reaped by a sweep that
    recorded nothing, so a reparented pane descendant could still run.
    """
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)

    def never_stop(process: psutil.Process) -> None:
        raise AssertionError(f"an absent runner must not be signalled: {process.pid}")

    with pytest.raises(OwnerStopUnproven) as unproven:
        end_runner_owner(tmp_path, record, stop_runner=never_stop)

    assert unproven.value.runner == "absent"
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None
    # A retry has nothing new to verify either.
    with pytest.raises(OwnerStopUnproven):
        end_runner_owner(tmp_path, read_runner_owner(tmp_path, _RUNNER_ID))


def test_live_runner_without_a_terminal_is_stopped_but_unproven(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes], terminals_root: Path
) -> None:
    record = _record(tmp_path, fake_runner.pid)

    with pytest.raises(OwnerStopUnproven) as unproven:
        end_runner_owner(tmp_path, record, stop_runner=_reap_then_stop(fake_runner))

    assert unproven.value.runner == "stopped"
    assert fake_runner.poll() is not None
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None


def test_another_live_process_at_the_recorded_pid_is_refused(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes], terminals_root: Path
) -> None:
    """
    A live PID with another start stamp proves nothing, so nothing is signalled.

    It is a reused PID or a moved clock. Reading it as "the runner is gone"
    could report a live runner as absent.
    """
    record = _record(tmp_path, fake_runner.pid)
    other = record.model_copy(update={"owner_start_stamp": record.owner_start_stamp - 3600})

    def never_stop(process: psutil.Process) -> None:
        raise AssertionError(f"an unverified process must not be signalled: {process.pid}")

    with pytest.raises(RunnerOwnerError, match=r"^record_mismatch$"):
        end_runner_owner(tmp_path, other, stop_runner=never_stop)

    assert fake_runner.poll() is None
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None


@pytest.mark.parametrize("field", ["pid_ns", "boot_id"])
def test_owner_from_another_process_domain_is_refused(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes], terminals_root: Path, field: str
) -> None:
    """A PID from another namespace or boot cannot be probed from here."""
    record = _record(tmp_path, fake_runner.pid)
    foreign = record.model_copy(
        update={
            "owner": owner_claim.ProcessIdentity(
                **{**record.owner.as_dict(), field: "foreign-domain"}  # type: ignore[arg-type]
            )
        }
    )

    with pytest.raises(RunnerOwnerError, match=r"^unavailable_probe$"):
        end_runner_owner(tmp_path, foreign, stop_runner=_reap_then_stop(fake_runner))

    assert fake_runner.poll() is None
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None


@pytest.mark.parametrize("harness", ["opencode-native", "cursor-native", None])
def test_harness_without_a_terminal_owner_contract_is_refused(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    harness: str | None,
) -> None:
    """A harness with no owner contract here is refused before anything is signalled."""
    record = _record(tmp_path, fake_runner.pid, harness=harness)

    with pytest.raises(RunnerOwnerError, match=r"^unsupported_harness$"):
        end_runner_owner(tmp_path, record, stop_runner=_reap_then_stop(fake_runner))

    assert fake_runner.poll() is None


def test_runner_that_survives_its_stop_is_pending(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes], terminals_root: Path
) -> None:
    """No receipt is written while the exact runner process is still alive."""
    record = _record(tmp_path, fake_runner.pid)

    with pytest.raises(RunnerOwnerError, match=r"^process_pending$"):
        end_runner_owner(tmp_path, record, stop_runner=lambda _process: None)

    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None


def test_terminals_left_by_a_dead_runner_are_stopped(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A killed runner leaves its tmux servers; only the ones it claimed are ended."""
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    live = _claim_terminal(terminals_root, "live", record.owner)
    stale = _claim_terminal(terminals_root, "stale", record.owner)
    other_owner = owner_claim.ProcessIdentity.capture(os.getpid())
    foreign = _claim_terminal(terminals_root, "foreign", other_owner)
    killed: list[str] = []

    def fake_tmux(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        socket, command = argv[2], argv[3]
        if command == "list-panes":
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")
        assert command == "kill-server"
        killed.append(Path(socket).parent.name)
        if Path(socket).parent == stale:
            return subprocess.CompletedProcess(
                argv, 1, stdout=b"", stderr=b"no server running on " + socket.encode()
            )
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_tmux)

    receipt = end_runner_owner(tmp_path, record)

    assert sorted(killed) == ["omnigent-terminal-live", "omnigent-terminal-stale"]
    assert receipt.result == "stopped"
    assert receipt.runner == "absent"
    assert (receipt.terminals_stopped, receipt.terminals_absent) == (1, 1)
    assert not live.exists() and not stale.exists()
    assert foreign.exists()


def test_terminal_that_cannot_be_ended_keeps_the_owner_pending(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    stuck = _claim_terminal(terminals_root, "stuck", record.owner)

    def failing_tmux(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if argv[3] == "list-panes":
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")
        return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=b"permission denied")

    monkeypatch.setattr(subprocess, "run", failing_tmux)

    with pytest.raises(RunnerOwnerError, match=r"^process_pending$"):
        end_runner_owner(tmp_path, record)

    assert stuck.exists()
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_real_tmux_server_and_pane_of_a_dead_runner_are_ended(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real tmux server left by a killed runner ends with its pane process."""
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    # A short root keeps the tmux socket path inside the Unix socket limit.
    root = Path(tempfile.mkdtemp(prefix="owner-end-"))
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: root)
    directory = _claim_terminal(root, "real", record.owner)
    socket = directory / "tmux.sock"
    socket.unlink()
    tmux = ["tmux", "-S", str(socket), "-f", os.devnull]
    try:
        subprocess.run([*tmux, "new-session", "-d", "-s", "main", "sleep", "600"], check=True)
        pane_pid = int(
            subprocess.run(
                [*tmux, "list-panes", "-a", "-F", "#{pane_pid}"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )

        receipt = end_runner_owner(tmp_path, record)

        assert receipt.result == "stopped"
        assert (receipt.runner, receipt.terminals_stopped) == ("absent", 1)
        assert _exited(pane_pid)
        assert not directory.exists()
    finally:
        subprocess.run([*tmux, "kill-server"], check=False, capture_output=True)
        shutil.rmtree(root, ignore_errors=True)


def test_pane_process_tree_is_stopped_and_proven_gone(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    pane_tree: tuple[subprocess.Popen[bytes], int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pane that ignores the server's end is stopped with its descendants."""
    pane, child = pane_tree
    record = _record(tmp_path, fake_runner.pid)
    directory = _claim_terminal(terminals_root, "tree", record.owner)
    monkeypatch.setattr(subprocess, "run", _tmux_with_pane(pane, pane_exits=False))

    receipt = end_runner_owner(tmp_path, record, stop_runner=_reap_then_stop(fake_runner))

    assert (receipt.result, receipt.runner, receipt.terminals_stopped) == ("stopped", "stopped", 1)
    assert _exited(pane.pid) and _exited(child)
    assert not directory.exists()
    stored = read_runner_owner(tmp_path, _RUNNER_ID)
    assert (stored.receipt, stored.unverified) == (receipt, [])


def test_descendant_that_outlives_its_pane_keeps_the_stop_incomplete(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    pane_tree: tuple[subprocess.Popen[bytes], int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A reparented descendant is no proof of absence, even once its terminal is gone.

    The pane exits with its server while its child keeps running under a new
    parent. Signals that cannot take effect leave that child running.
    """
    pane, child = pane_tree
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    directory = _claim_terminal(terminals_root, "tree", record.owner)
    monkeypatch.setattr(subprocess, "run", _tmux_with_pane(pane, pane_exits=True))
    monkeypatch.setattr(runner_owner, "signal_identities", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner_owner, "_STOP_GRACE_S", 0.2)
    monkeypatch.setattr(runner_owner, "_KILL_GRACE_S", 0.2)

    with pytest.raises(OwnerStopIncomplete) as incomplete:
        end_runner_owner(tmp_path, record)

    assert incomplete.value.surviving_pids == [child]
    assert not directory.exists()
    assert not _exited(child)
    stored = read_runner_owner(tmp_path, _RUNNER_ID)
    assert stored.receipt is None
    assert [process.pid for process in stored.unverified] == [child]

    # A repeated request still finds the child through the record alone.
    monkeypatch.setattr(runner_owner, "signal_identities", _proc.signal_identities)
    receipt = end_runner_owner(tmp_path, stored)

    assert (receipt.result, receipt.runner) == ("stopped", "absent")
    assert _exited(child)
    assert read_runner_owner(tmp_path, _RUNNER_ID).unverified == []


def test_reused_pid_of_an_unverified_process_is_not_owned(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    pane_tree: tuple[subprocess.Popen[bytes], int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live process at a kept PID with another start stamp is never signalled."""
    _pane, unrelated = pane_tree
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    stamp = process_create_time(unrelated)
    assert stamp is not None
    record = record.model_copy(
        update={"unverified": [OwnedProcess(pid=unrelated, start_stamp=stamp - 3600)]}
    )
    _claim_terminal(terminals_root, "gone", record.owner)
    monkeypatch.setattr(subprocess, "run", _tmux_server_gone)

    receipt = end_runner_owner(tmp_path, record)

    assert receipt.result == "already_absent"
    assert not _exited(unrelated)


@pytest.mark.parametrize(
    "list_panes",
    [
        subprocess.TimeoutExpired(["tmux"], 10.0),
        OSError("tmux could not run"),
        subprocess.CompletedProcess(["tmux"], 1, stdout=b"", stderr=b"server busy"),
    ],
    ids=["timeout", "os-error", "failed-exit"],
)
def test_panes_that_cannot_be_listed_refuse_before_any_signal(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    list_panes: BaseException | subprocess.CompletedProcess[bytes],
) -> None:
    """An unlisted pane tree cannot be proven gone, so no stop may start."""
    record = _record(tmp_path, fake_runner.pid)
    directory = _claim_terminal(terminals_root, "busy", record.owner)
    commands: list[str] = []

    def tmux(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(argv[3])
        if isinstance(list_panes, BaseException):
            raise list_panes
        return list_panes

    def never_stop(process: psutil.Process) -> None:
        raise AssertionError(f"nothing may be signalled before the panes are listed: {process}")

    monkeypatch.setattr(subprocess, "run", tmux)

    with pytest.raises(RunnerOwnerError, match=r"^process_pending$"):
        end_runner_owner(tmp_path, record, stop_runner=never_stop)

    assert commands == ["list-panes"]
    assert fake_runner.poll() is None
    assert directory.exists()
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None


def test_server_that_is_already_gone_has_no_panes(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tmux reporting no server on the socket is proof of no panes, not a failure."""
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    directory = _claim_terminal(terminals_root, "gone", record.owner)
    monkeypatch.setattr(subprocess, "run", _tmux_server_gone)

    receipt = end_runner_owner(tmp_path, record)

    assert (receipt.result, receipt.terminals_absent) == ("already_absent", 1)
    assert not directory.exists()


def _sweep(base: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    """Run the orphan sweep the way host maintenance runs it."""
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    return terminal_mod.reap_orphaned_terminals(
        functools.partial(runner_owner.reap_owned_terminal, base)
    )


def _tmux_ending_tree(
    pane: subprocess.Popen[bytes], child: int
) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    """Fake tmux whose ``kill-server`` ends the pane and its child, as SIGHUP does."""

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if argv[3] == "list-panes":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{pane.pid}\n".encode())
        assert argv[3] == "kill-server"
        os.kill(child, 9)
        pane.kill()
        pane.wait(timeout=5)
        # SIGKILL delivery is asynchronous; the sweep checks right after the kill.
        poll_until(lambda: _exited(child), timeout_s=5, interval_s=0.01)
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    return run


def test_terminal_reaped_by_the_sweep_first_is_proven_absent(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    pane_tree: tuple[subprocess.Popen[bytes], int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep records the pane tree it reaps, so the later stop can verify it."""
    pane, child = pane_tree
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    directory = _claim_terminal(terminals_root, "swept", record.owner)
    monkeypatch.setattr(subprocess, "run", _tmux_ending_tree(pane, child))

    assert _sweep(tmp_path, monkeypatch) == 1

    assert not directory.exists()
    swept = read_runner_owner(tmp_path, _RUNNER_ID)
    assert (swept.terminals, swept.unverified) == ([directory.name], [])

    receipt = end_runner_owner(tmp_path, swept)

    assert (receipt.result, receipt.runner) == ("already_absent", "absent")
    assert (receipt.terminals_stopped, receipt.terminals_absent) == (0, 1)


def test_descendant_that_outlives_the_sweep_keeps_the_stop_incomplete(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    pane_tree: tuple[subprocess.Popen[bytes], int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A pane child that ignores the sweep's SIGHUP is named until it is stopped.

    The sweep keeps its policy: it ends only the tmux server, so the child
    stays running under a new parent.
    """
    pane, child = pane_tree
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    _claim_terminal(terminals_root, "swept", record.owner)
    monkeypatch.setattr(subprocess, "run", _tmux_with_pane(pane, pane_exits=True))

    assert _sweep(tmp_path, monkeypatch) == 1

    assert not _exited(child)
    swept = read_runner_owner(tmp_path, _RUNNER_ID)
    assert [process.pid for process in swept.unverified] == [child]

    monkeypatch.setattr(runner_owner, "signal_identities", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner_owner, "_STOP_GRACE_S", 0.2)
    monkeypatch.setattr(runner_owner, "_KILL_GRACE_S", 0.2)
    with pytest.raises(OwnerStopIncomplete) as incomplete:
        end_runner_owner(tmp_path, swept)

    assert incomplete.value.surviving_pids == [child]
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None

    monkeypatch.setattr(runner_owner, "signal_identities", _proc.signal_identities)
    receipt = end_runner_owner(tmp_path, read_runner_owner(tmp_path, _RUNNER_ID))

    assert (receipt.result, receipt.terminals_absent) == ("stopped", 1)
    assert _exited(child)


def test_sweep_keeps_a_terminal_whose_owner_record_is_busy(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While an owner stop holds the record, the sweep leaves the terminal to it."""
    record = _record(tmp_path, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    directory = _claim_terminal(terminals_root, "busy", record.owner)
    monkeypatch.setattr(subprocess, "run", _tmux_without_panes)
    lock_path = next((tmp_path / "runner-owners").glob("*.json")).with_suffix(".lock")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, sys, time; f = open(sys.argv[1], 'a');"
            " fcntl.flock(f, fcntl.LOCK_EX); print(flush=True); time.sleep(60)",
            str(lock_path),
        ],
        stdout=subprocess.PIPE,
    )
    try:
        assert holder.stdout is not None
        holder.stdout.readline()

        assert _sweep(tmp_path, monkeypatch) == 0
    finally:
        holder.kill()
        holder.wait(timeout=5)

    assert directory.exists()
    assert read_runner_owner(tmp_path, _RUNNER_ID).terminals == []


def test_sweep_reaps_a_terminal_without_an_owner_record_as_before(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    terminals_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dead = owner_claim.ProcessIdentity.capture(fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    directory = _claim_terminal(terminals_root, "unrecorded", dead)
    monkeypatch.setattr(subprocess, "run", _tmux_without_panes)

    assert _sweep(tmp_path, monkeypatch) == 1

    assert not directory.exists()
    assert not (tmp_path / "runner-owners").exists()


# --- Codex: the app-server process group is the native owner -----------------


@pytest.fixture
def fake_app_server() -> Iterator[subprocess.Popen[bytes]]:
    """
    A real process group standing in for a Codex app-server.

    Like the app-server, it leads its own process group, and it has one child
    in that group, as the app-server has its tool subprocesses.
    """
    proc = subprocess.Popen(
        ["sh", "-c", "sleep 300 & echo $! && wait"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert proc.stdout is not None
    child_pid = int(proc.stdout.readline())
    try:
        yield proc
    finally:
        for pid in (proc.pid, child_pid):
            with contextlib.suppress(OSError):
                os.kill(pid, 9)
        proc.wait(timeout=5)


def _group_member(leader: subprocess.Popen[bytes]) -> int:
    """Return the PID of the child that shares *leader*'s process group."""
    (member,) = [
        process.pid
        for process in psutil.process_iter()
        if process.pid != leader.pid and _pgid_or_none(process.pid) == leader.pid
    ]
    return member


def _pgid_or_none(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def test_process_group_is_recorded_only_for_a_recorded_runner(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    fake_app_server: subprocess.Popen[bytes],
) -> None:
    """A runner the host did not launch has no record, and none is invented."""
    assert record_owned_process_group(tmp_path, _RUNNER_ID, fake_app_server.pid) is False
    assert not (tmp_path / "runner-owners").exists()

    _record(tmp_path, fake_runner.pid, harness="codex-native")
    assert record_owned_process_group(tmp_path, _RUNNER_ID, fake_app_server.pid) is True
    # Recording the same group again keeps one entry.
    assert record_owned_process_group(tmp_path, _RUNNER_ID, fake_app_server.pid) is True

    stored = read_runner_owner(tmp_path, _RUNNER_ID)
    assert [(group.pid, group.start_stamp) for group in stored.process_groups] == [
        (fake_app_server.pid, process_create_time(fake_app_server.pid))
    ]


def test_codex_app_server_left_by_a_dead_runner_is_stopped(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    fake_app_server: subprocess.Popen[bytes],
    terminals_root: Path,
) -> None:
    """
    A disconnected Codex session whose runner crashed still has its app-server.

    The app-server leads its own process group, so the runner's death does not
    stop it. The stop ends the whole recorded group, not only its leader.
    """
    record = _record(tmp_path, fake_runner.pid, harness="codex-native")
    assert record_owned_process_group(tmp_path, _RUNNER_ID, fake_app_server.pid)
    member = _group_member(fake_app_server)
    fake_runner.kill()
    fake_runner.wait(timeout=5)

    receipt = end_runner_owner(tmp_path, record)

    assert (receipt.result, receipt.runner) == ("stopped", "absent")
    assert _exited(fake_app_server.pid) and _exited(member)
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt == receipt


def test_codex_session_whose_runner_closed_its_app_server_is_already_absent(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    fake_app_server: subprocess.Popen[bytes],
    terminals_root: Path,
) -> None:
    """
    An idle Codex session with an offline runner and no saved stop receipt.

    The runner closed its app-server and exited. The recorded process group
    lets the host prove that, so the result is a proof, not ``unproven``.
    """
    record = _record(tmp_path, fake_runner.pid, harness="codex-native")
    assert record_owned_process_group(tmp_path, _RUNNER_ID, fake_app_server.pid)
    os.killpg(fake_app_server.pid, 9)
    fake_app_server.wait(timeout=5)
    fake_runner.kill()
    fake_runner.wait(timeout=5)

    def never_stop(process: psutil.Process) -> None:
        raise AssertionError(f"an absent runner must not be signalled: {process.pid}")

    receipt = end_runner_owner(tmp_path, record, stop_runner=never_stop)

    assert (receipt.result, receipt.runner) == ("already_absent", "absent")
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt == receipt


def test_codex_group_member_whose_leader_exited_is_reported_not_signalled(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    fake_app_server: subprocess.Popen[bytes],
    terminals_root: Path,
) -> None:
    """
    A process left in a group whose leader has exited cannot be verified.

    It may be a tool subprocess of the dead app-server, or a later group at
    the same id. The stop reports it and signals nothing; once it is gone,
    the same request is a proof.
    """
    record = _record(tmp_path, fake_runner.pid, harness="codex-native")
    assert record_owned_process_group(tmp_path, _RUNNER_ID, fake_app_server.pid)
    member = _group_member(fake_app_server)
    fake_app_server.kill()
    fake_app_server.wait(timeout=5)
    fake_runner.kill()
    fake_runner.wait(timeout=5)

    with pytest.raises(OwnerStopIncomplete) as incomplete:
        end_runner_owner(tmp_path, record)

    assert incomplete.value.surviving_pids == [member]
    assert not _exited(member)
    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None

    os.kill(member, 9)
    poll_until(lambda: _exited(member), timeout_s=5, interval_s=0.05)
    assert end_runner_owner(tmp_path, record).result == "already_absent"


def test_reused_pid_of_a_recorded_process_group_is_not_owned(
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    fake_app_server: subprocess.Popen[bytes],
    terminals_root: Path,
) -> None:
    """
    Another process group now at the recorded PID is never signalled.

    The kernel reuses a PID only once no process uses it as a group id, so
    the recorded group is gone and the processes now in it belong to others.
    """
    _record(tmp_path, fake_runner.pid, harness="codex-native")
    assert record_owned_process_group(tmp_path, _RUNNER_ID, fake_app_server.pid)
    stored = read_runner_owner(tmp_path, _RUNNER_ID)
    earlier = stored.model_copy(
        update={
            "process_groups": [
                group.model_copy(update={"start_stamp": group.start_stamp - 3600})
                for group in stored.process_groups
            ]
        }
    )
    runner_owner._store(tmp_path / "runner-owners", earlier)
    member = _group_member(fake_app_server)
    fake_runner.kill()
    fake_runner.wait(timeout=5)

    receipt = end_runner_owner(tmp_path, earlier)

    assert receipt.result == "already_absent"
    assert fake_app_server.poll() is None and not _exited(member)


def test_codex_runner_without_a_recorded_app_server_is_unproven(
    tmp_path: Path, fake_runner: subprocess.Popen[bytes], terminals_root: Path
) -> None:
    """Nothing recorded means nothing to verify the Codex app-server against."""
    record = _record(tmp_path, fake_runner.pid, harness="codex-native")
    fake_runner.kill()
    fake_runner.wait(timeout=5)

    with pytest.raises(OwnerStopUnproven):
        end_runner_owner(tmp_path, record)

    assert read_runner_owner(tmp_path, _RUNNER_ID).receipt is None
