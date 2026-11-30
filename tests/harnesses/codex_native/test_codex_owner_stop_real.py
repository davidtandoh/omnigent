"""The owner stop ends a real Codex app-server that a dead runner left behind.

The real ``codex`` binary runs only as a local process in a temporary Codex
home. No Omnigent server or host daemon is contacted.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import psutil
import pytest

import omnigent.inner.terminal as terminal_mod
from omnigent.host.runner_owner import end_runner_owner, read_runner_owner, write_runner_owner
from omnigent.process_logging import DATA_DIR_ENV_VAR
from omnigent.runner.identity import RUNNER_ID_ENV_VAR
from tests._helpers.polling import poll_until

_RUNNER_ID = "runner_token_real_codex_owner_stop"

# A stand-in runner: it starts the real Codex app-server through the same
# launcher a runner uses, reports the app-server PID, then idles like a
# session waiting for its next turn.
_RUNNER_SCRIPT = """
import asyncio, sys, time
from pathlib import Path

from omnigent.harnesses.codex_native.app_server import CodexNativeAppServer

root, codex_path, go_file = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
while not go_file.exists():
    time.sleep(0.05)


async def main() -> None:
    server = CodexNativeAppServer(
        codex_path=codex_path,
        socket_path=root / "codex.sock",
        codex_home=root / "codex-home",
        env={},
        config_overrides=[],
        cwd=root / "work",
        bridge_dir=root / "bridge",
        python_executable=sys.executable,
    )
    await server._spawn_app_server_process(f"unix://{root / 'codex.sock'}")
    print(server.proc.pid, flush=True)
    await asyncio.Event().wait()


asyncio.run(main())
"""


def _running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.fixture
def root() -> Iterator[Path]:
    """A short private root, so the Codex socket path fits the Unix limit."""
    path = Path(tempfile.mkdtemp(prefix="codex-owner-"))
    for name in ("codex-home", "work", "bridge", "data", "terminals"):
        (path / name).mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.mark.skipif(shutil.which("codex") is None, reason="codex CLI not installed")
def test_real_codex_app_server_of_a_killed_runner_is_stopped_and_proven_gone(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A disconnected Codex session: the runner died and its app-server lives on.

    The app-server leads its own process group, so killing the runner leaves
    it and its children running. The host, holding only the owner record,
    ends that exact group and returns a durable receipt.
    """
    codex = shutil.which("codex")
    assert codex is not None
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: root / "terminals")
    data = root / "data"
    env = {
        **os.environ,
        DATA_DIR_ENV_VAR: str(data),
        RUNNER_ID_ENV_VAR: _RUNNER_ID,
        "OMNIGENT_CODEX_NATIVE_STATE_DIR": str(root / "codex-state"),
    }
    go_file = root / "go"
    runner = subprocess.Popen(
        [sys.executable, "-c", _RUNNER_SCRIPT, str(root), codex, str(go_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        text=True,
    )
    owned: list[int] = []
    try:
        # The host records the runner it launched before the runner starts work.
        record = write_runner_owner(
            data,
            session_id="conv_real_codex",
            runner_id=_RUNNER_ID,
            host_id="host_real_codex",
            endpoint="http://localhost:8000",
            harness="codex-native",
            pid=runner.pid,
        )
        go_file.touch()
        assert runner.stdout is not None
        line = runner.stdout.readline()
        if not line.strip():
            pytest.skip("precondition: the runner could not start the real Codex app-server")
        app_server_pid = int(line)
        _require_app_server_ready(root / "codex.sock", app_server_pid)
        group = [
            process.pid
            for process in psutil.process_iter()
            if _pgid_or_none(process.pid) == app_server_pid
        ]
        owned.extend(group)
        assert app_server_pid in group
        recorded = read_runner_owner(data, _RUNNER_ID).process_groups
        assert [leader.pid for leader in recorded] == [app_server_pid]

        # The runner dies without a clean shutdown; the session is now disconnected.
        runner.kill()
        runner.wait(timeout=10)
        assert _running(app_server_pid), "the app-server must outlive its runner"

        receipt = end_runner_owner(data, record)

        assert (receipt.result, receipt.runner) == ("stopped", "absent")
        assert not any(_running(pid) for pid in group)
        assert read_runner_owner(data, _RUNNER_ID).receipt == receipt
        # The receipt is durable: a repeated request returns it unchanged.
        assert end_runner_owner(data, record) == receipt
    finally:
        if runner.poll() is None:
            runner.kill()
        runner.wait(timeout=10)
        for pid in owned:
            if _running(pid):
                os.kill(pid, 9)


def _require_app_server_ready(socket: Path, app_server_pid: int) -> None:
    """Skip unless the real app-server opens its socket; end its group if not."""
    try:
        poll_until(
            lambda: socket.exists() or not _running(app_server_pid),
            timeout_s=30,
            interval_s=0.1,
        )
    except AssertionError:
        pass
    if socket.exists() and _running(app_server_pid):
        return
    with contextlib.suppress(OSError):
        os.killpg(app_server_pid, signal.SIGKILL)
    pytest.skip("precondition: the real Codex app-server did not open its socket on this host")


def _pgid_or_none(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except OSError:
        return None
