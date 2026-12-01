"""The host daemon records each runner it launches and ends exactly that owner."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

import omnigent.inner.terminal as terminal_mod
from omnigent.host.connect import HostProcess, _RunnerHandle
from omnigent.host.frames import (
    HostLaunchRunnerFrame,
    HostStopSessionOwnerFrame,
    HostStopSessionOwnerResultFrame,
)
from omnigent.host.identity import HostIdentity
from omnigent.host.runner_owner import (
    read_runner_owner,
    record_owned_process_group,
    write_runner_owner,
)
from omnigent.inner._proc import process_create_time
from omnigent.native import owner_claim
from omnigent.process_logging import DATA_DIR_ENV_VAR
from omnigent.runner.identity import token_bound_runner_id

_SESSION_ID = "conv_stop_proof"
_RUNNER_ID = "runner_token_0123456789abcdef0123456789abcdef"
_HOST_ID = "host_stop_owner"
_SERVER_URL = "http://localhost:8000"


@pytest.fixture
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated host data directory and an empty terminal-instance root."""
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(root))
    terminals = tmp_path / "terminals"
    terminals.mkdir()
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: terminals)
    return root


@pytest.fixture
def host(data_root: Path) -> Iterator[HostProcess]:
    process = HostProcess(
        identity=HostIdentity(host_id=_HOST_ID, name="stop-owner-test"),
        server_url=_SERVER_URL,
    )
    try:
        yield process
    finally:
        process._cleanup_runners()
        for task in process._watcher_tasks:
            task.cancel()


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


def _record_owner(
    data_root: Path,
    pid: int,
    *,
    session_id: str = _SESSION_ID,
    host_id: str = _HOST_ID,
    endpoint: str = _SERVER_URL,
    harness: str = "claude-native",
) -> None:
    write_runner_owner(
        data_root,
        session_id=session_id,
        runner_id=_RUNNER_ID,
        host_id=host_id,
        endpoint=endpoint,
        harness=harness,
        pid=pid,
    )


def _claim_terminal_without_panes(data_root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give the recorded runner one terminal whose fake tmux server has no pane left."""
    owner = read_runner_owner(data_root, _RUNNER_ID).owner
    directory = terminal_mod._terminals_tmp_root() / "omnigent-terminal-owned"
    directory.mkdir()
    lines = [str(owner.pid), f"pid_ns={owner.pid_ns}", f"boot={owner.boot_id or ''}"]
    (directory / owner_claim.OWNER_PID_FILENAME).write_text("\n".join(lines) + "\n")
    (directory / "tmux.sock").touch()

    def tmux(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert argv[3] in ("list-panes", "kill-server")
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", tmux)
    return directory


def _stop_frame(session_id: str = _SESSION_ID) -> HostStopSessionOwnerFrame:
    return HostStopSessionOwnerFrame(
        request_id="req_so_1", session_id=session_id, runner_id=_RUNNER_ID
    )


async def test_launch_records_the_runner_owner(
    host: HostProcess,
    data_root: Path,
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner record exists from launch, so a later host can still end the runner."""
    monkeypatch.setattr("omnigent.host.connect.harness_is_configured", lambda harness: True)
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(
        host, "_spawn_runner_proc", Mock(return_value=(fake_runner, tmp_path / "runner.log"))
    )

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="req_launch",
            binding_token="token_stop_owner",
            workspace=str(workspace),
            harness="claude-native",
            session_id=_SESSION_ID,
        )
    )

    assert result.status == "launched", result.error
    record = read_runner_owner(data_root, token_bound_runner_id("token_stop_owner"))
    assert (record.session_id, record.host_id, record.endpoint, record.harness) == (
        _SESSION_ID,
        _HOST_ID,
        _SERVER_URL,
        "claude-native",
    )
    assert record.owner.pid == fake_runner.pid
    assert record.receipt is None


async def test_tracked_live_runner_is_stopped(
    host: HostProcess,
    data_root: Path,
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _record_owner(data_root, fake_runner.pid)
    _claim_terminal_without_panes(data_root, monkeypatch)
    host._runners[_RUNNER_ID] = _RunnerHandle(
        proc=fake_runner,
        log_path=tmp_path / "runner.log",
        session_id=_SESSION_ID,
        create_time=process_create_time(fake_runner.pid),
    )

    result = await host._handle_stop_session_owner(_stop_frame())

    assert isinstance(result, HostStopSessionOwnerResultFrame)
    assert (result.request_id, result.status, result.reason) == ("req_so_1", "stopped", None)
    assert result.runner == "stopped"
    assert result.owner is not None and result.owner["pid"] == fake_runner.pid
    assert fake_runner.poll() is not None
    # The stop was intentional: the exit watcher must not report a crash.
    assert _RUNNER_ID not in host._runners
    assert read_runner_owner(data_root, _RUNNER_ID).receipt is not None


async def test_disconnected_codex_runner_and_its_app_server_are_stopped(
    host: HostProcess,
    data_root: Path,
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
) -> None:
    """
    A Codex runner that lost its connection is stopped with its app-server.

    The fake runner exits on SIGTERM without closing the app-server, as a
    runner killed mid-shutdown does. The app-server leads its own process
    group, so the host ends the recorded group and proves it gone.
    """
    _record_owner(data_root, fake_runner.pid, harness="codex-native")
    app_server = subprocess.Popen(
        ["sleep", "300"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert record_owned_process_group(data_root, _RUNNER_ID, app_server.pid)
        host._runners[_RUNNER_ID] = _RunnerHandle(
            proc=fake_runner,
            log_path=tmp_path / "runner.log",
            session_id=_SESSION_ID,
            create_time=process_create_time(fake_runner.pid),
        )

        result = await host._handle_stop_session_owner(_stop_frame())

        assert (result.status, result.reason, result.runner) == ("stopped", None, "stopped")
        assert fake_runner.poll() is not None
        assert app_server.wait(timeout=5) is not None
        assert read_runner_owner(data_root, _RUNNER_ID).receipt is not None
    finally:
        if app_server.poll() is None:
            app_server.kill()
        app_server.wait(timeout=5)


async def test_idle_codex_session_with_an_offline_runner_is_proven_absent(
    host: HostProcess, data_root: Path, fake_runner: subprocess.Popen[bytes]
) -> None:
    """
    An idle Codex session, its runner offline, with no saved stop receipt.

    The runner closed its app-server and exited some time ago, and this host
    no longer tracks it. The owner record alone proves both gone.
    """
    _record_owner(data_root, fake_runner.pid, harness="codex-native")
    app_server = subprocess.Popen(
        ["sleep", "300"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert record_owned_process_group(data_root, _RUNNER_ID, app_server.pid)
    app_server.kill()
    app_server.wait(timeout=5)
    fake_runner.kill()
    fake_runner.wait(timeout=5)

    first = await host._handle_stop_session_owner(_stop_frame())
    second = await host._handle_stop_session_owner(_stop_frame())

    assert (first.status, first.reason, first.runner) == ("already_absent", None, "absent")
    assert first.ended_at is not None
    assert second == first


async def test_tracked_durable_runner_without_custody_proof_stays_tracked_and_running(
    host: HostProcess,
    data_root: Path,
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
) -> None:
    """A durable owner is stopped only through its verified custody record."""
    _record_owner(data_root, fake_runner.pid)
    handle = _RunnerHandle(
        proc=fake_runner,
        log_path=tmp_path / "runner.log",
        session_id=_SESSION_ID,
        durable=True,
        create_time=process_create_time(fake_runner.pid),
    )
    host._runners[_RUNNER_ID] = handle

    result = await host._handle_stop_session_owner(_stop_frame())

    assert result.status == "refused", result
    assert result.ended_at is None
    assert fake_runner.poll() is None
    assert host._runners.get(_RUNNER_ID) is handle
    assert not handle.stop_requested
    assert read_runner_owner(data_root, _RUNNER_ID).receipt is None


async def test_runner_that_cannot_be_signalled_is_refused_promptly(
    host: HostProcess,
    data_root: Path,
    fake_runner: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A denied signal is answered as a named refusal, not left to time out."""
    _record_owner(data_root, fake_runner.pid)

    def denied(process: psutil.Process) -> None:
        raise psutil.AccessDenied(process.pid)

    monkeypatch.setattr(psutil.Process, "terminate", denied)

    result = await host._handle_stop_session_owner(_stop_frame())

    assert (result.status, result.reason) == ("refused", "unavailable_probe")
    assert fake_runner.poll() is None
    assert read_runner_owner(data_root, _RUNNER_ID).receipt is None


async def test_owner_record_that_cannot_be_written_is_refused_promptly(
    host: HostProcess,
    data_root: Path,
    fake_runner: subprocess.Popen[bytes],
) -> None:
    """Without a writable record there is no durable result to return."""
    _record_owner(data_root, fake_runner.pid)
    records = data_root / "runner-owners"
    records.chmod(0o500)
    try:
        result = await host._handle_stop_session_owner(_stop_frame())
    finally:
        records.chmod(0o700)

    assert (result.status, result.reason) == ("refused", "process_pending")
    assert fake_runner.poll() is None
    assert read_runner_owner(data_root, _RUNNER_ID).receipt is None


async def test_exited_runner_is_already_absent_and_the_result_repeats(
    host: HostProcess,
    data_root: Path,
    fake_runner: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that no longer tracks the runner still proves it absent from the record."""
    _record_owner(data_root, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)
    directory = _claim_terminal_without_panes(data_root, monkeypatch)
    (directory / "tmux.sock").unlink()

    first = await host._handle_stop_session_owner(_stop_frame())
    second = await host._handle_stop_session_owner(_stop_frame())

    assert (first.status, first.runner) == ("already_absent", "absent")
    assert (first.terminals_stopped, first.terminals_absent) == (0, 1)
    assert first.ended_at is not None
    assert second == first


async def test_runner_without_a_recorded_terminal_is_unproven(
    host: HostProcess, data_root: Path, fake_runner: subprocess.Popen[bytes]
) -> None:
    """A terminal that ended unrecorded leaves its pane processes unverified."""
    _record_owner(data_root, fake_runner.pid)
    fake_runner.kill()
    fake_runner.wait(timeout=5)

    result = await host._handle_stop_session_owner(_stop_frame())

    assert (result.status, result.reason, result.runner) == ("unproven", None, "absent")
    assert result.ended_at is None
    assert result.owner is not None and result.owner["pid"] == fake_runner.pid
    assert read_runner_owner(data_root, _RUNNER_ID).receipt is None


async def test_runner_without_an_owner_record_is_refused(
    host: HostProcess,
    data_root: Path,
    tmp_path: Path,
    fake_runner: subprocess.Popen[bytes],
) -> None:
    """A tracked process alone is not ownership: the exact record is required."""
    host._runners[_RUNNER_ID] = _RunnerHandle(
        proc=fake_runner, log_path=tmp_path / "runner.log", session_id=_SESSION_ID
    )

    result = await host._handle_stop_session_owner(_stop_frame())

    assert (result.status, result.reason) == ("refused", "ownership_unknown")
    assert result.ended_at is None
    assert fake_runner.poll() is None
    assert _RUNNER_ID in host._runners


@pytest.mark.parametrize(
    "scope",
    [
        {"session_id": "conv_other_session"},
        {"host_id": "host_other"},
        {"endpoint": "http://other.example.test"},
    ],
    ids=["session", "host", "endpoint"],
)
async def test_record_for_another_scope_is_refused(
    host: HostProcess,
    data_root: Path,
    fake_runner: subprocess.Popen[bytes],
    scope: dict[str, str],
) -> None:
    """A record for another session, host or server never authorizes a stop."""
    _record_owner(data_root, fake_runner.pid, **scope)

    result = await host._handle_stop_session_owner(_stop_frame())

    assert (result.status, result.reason) == ("refused", "scope_mismatch")
    assert fake_runner.poll() is None
    assert read_runner_owner(data_root, _RUNNER_ID).receipt is None


async def test_codex_owner_on_a_host_without_process_groups_is_refused(
    host: HostProcess,
    data_root: Path,
    fake_runner: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without POSIX process groups the app-server group cannot be verified.

    The runner records no group, and the host answers with a refusal before
    it signals anything instead of failing without an answer.
    """
    from omnigent.host import runner_owner

    _record_owner(data_root, fake_runner.pid, harness="codex-native")
    monkeypatch.setattr(runner_owner, "IS_POSIX", False)
    app_server = subprocess.Popen(
        ["sleep", "300"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert not record_owned_process_group(data_root, _RUNNER_ID, app_server.pid)
        assert read_runner_owner(data_root, _RUNNER_ID).process_groups == []

        result = await host._handle_stop_session_owner(_stop_frame())

        assert (result.status, result.reason) == ("refused", "unsupported_harness")
        assert fake_runner.poll() is None
        assert app_server.poll() is None
        assert read_runner_owner(data_root, _RUNNER_ID).receipt is None
    finally:
        app_server.kill()
        app_server.wait(timeout=5)
