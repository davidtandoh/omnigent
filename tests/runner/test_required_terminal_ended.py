"""A required native terminal that ends leaves a recorded ended state."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from omnigent.inner.terminal import TerminalInstance
from omnigent.runner.resource_registry import (
    ANTIGRAVITY_NATIVE_TERMINAL_ROLE,
    CLAUDE_NATIVE_TERMINAL_ROLE,
    CODEX_NATIVE_TERMINAL_ROLE,
    KIRO_NATIVE_TERMINAL_ROLE,
    RequiredTerminalState,
    SessionResourceRegistry,
    TerminalExitEvent,
    TerminalLifecycle,
)
from omnigent.terminals import TerminalRegistry
from tests.runner.helpers import make_test_terminal_instance

_SESSION_ID = "conv_native_owner"

# Wrappers whose native agent runs in a required terminal.
_REQUIRED_WRAPPERS = [
    pytest.param("claude", CLAUDE_NATIVE_TERMINAL_ROLE, id="claude"),
    pytest.param("kiro", KIRO_NATIVE_TERMINAL_ROLE, id="kiro"),
    pytest.param("antigravity", ANTIGRAVITY_NATIVE_TERMINAL_ROLE, id="antigravity"),
]


class _Observed:
    """A registry with one observed terminal and its captured notifications."""

    def __init__(self, tmp_path: Path, terminal_name: str) -> None:
        self.terminals = TerminalRegistry()
        self.registry = SessionResourceRegistry(terminal_registry=self.terminals)
        self.instance = make_test_terminal_instance(terminal_name, "main", tmp_path)
        self.terminal_name = terminal_name
        self.terminal_id = f"terminal_{terminal_name}_main"
        self.exits: list[TerminalExitEvent] = []
        self.states: list[RequiredTerminalState] = []
        self.watcher: dict[str, object] = {}
        self.registry.set_terminal_exit_publisher(self.exits.append)
        self.registry.set_required_terminal_state_publisher(self.states.append)
        self.registry.set_session_status_publisher(lambda _sid, _status, _reason=None: None)

    def seed(self, instance: TerminalInstance) -> None:
        """Register *instance* as the session's terminal without starting tmux."""
        instance.start_idle_watcher_thread = (  # type: ignore[method-assign]
            lambda *_args, **kwargs: self.watcher.update(kwargs)
        )
        self.terminals._by_conversation.setdefault(_SESSION_ID, {})[
            (self.terminal_name, "main")
        ] = instance

    async def observe(self, role: str, *, required: bool = True) -> None:
        self.seed(self.instance)
        observe = (
            self.registry.observe_required_terminal
            if required
            else self.registry.observe_auxiliary_terminal
        )
        await observe(_SESSION_ID, self.terminal_name, "main", self.instance, resource_role=role)


def _ended(states: list[RequiredTerminalState]) -> list[RequiredTerminalState]:
    return [state for state in states if state.state == "ended"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("terminal_name", "role"), _REQUIRED_WRAPPERS)
async def test_close_of_an_exited_required_terminal_reports_the_exit(
    tmp_path: Path, terminal_name: str, role: str
) -> None:
    """
    A close request that follows the native process's own exit is an exit.

    The wrapper's attach client sees the dead pane and deletes the terminal
    resource. That request can reach the runner before its exit watcher fires.
    The exit must still be published, or the session keeps its last status.
    """
    observed = _Observed(tmp_path, terminal_name)
    await observed.observe(role)
    before = int(time.time())

    # The native process exited by itself; no watcher callback has run yet.
    observed.instance.running = False
    closed = await observed.registry.close_terminal(
        _SESSION_ID, observed.terminal_id, report_prior_exit=True
    )

    # The exit removed the terminal; the request itself closed nothing.
    assert closed is False
    assert [(event.session_id, event.lifecycle) for event in observed.exits] == [
        (_SESSION_ID, TerminalLifecycle.REQUIRED)
    ]
    assert [state.state for state in observed.states] == ["live", "ended"]
    ended = observed.states[-1]
    assert ended.session_id == _SESSION_ID
    assert ended.ended_at is not None
    assert before <= ended.ended_at <= int(time.time())
    assert observed.terminals.get(_SESSION_ID, terminal_name, "main") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("terminal_name", "role"), _REQUIRED_WRAPPERS)
async def test_watched_exit_of_a_required_terminal_records_the_exit_time(
    tmp_path: Path, terminal_name: str, role: str
) -> None:
    """The exit watcher's own report records the ended state once, with the exit status."""
    observed = _Observed(tmp_path, terminal_name)
    await observed.observe(role)
    observed.instance._last_exit_status = 0
    before = int(time.time())

    observed.instance.running = False
    on_exit = observed.watcher["on_exit"]
    assert callable(on_exit)
    on_exit()
    await observed.registry.wait_for_terminal_exit_cleanup()
    # The wrapper's close request loses the race and finds nothing to close.
    assert not await observed.registry.close_terminal(
        _SESSION_ID, observed.terminal_id, report_prior_exit=True
    )

    assert len(observed.exits) == 1
    ended = _ended(observed.states)
    assert len(ended) == 1
    assert ended[0].exit_status == 0
    assert ended[0].ended_at is not None
    assert before <= ended[0].ended_at <= int(time.time())


@pytest.mark.asyncio
async def test_exit_watcher_and_close_request_report_one_exit(tmp_path: Path) -> None:
    """A close request racing the exit watcher does not publish the exit twice."""
    observed = _Observed(tmp_path, "claude")
    await observed.observe(CLAUDE_NATIVE_TERMINAL_ROLE)
    observed.instance.running = False
    on_exit = observed.watcher["on_exit"]
    assert callable(on_exit)

    on_exit()
    closed, _ = await asyncio.gather(
        observed.registry.close_terminal(
            _SESSION_ID, observed.terminal_id, report_prior_exit=True
        ),
        observed.registry.wait_for_terminal_exit_cleanup(),
    )
    await observed.registry.wait_for_terminal_exit_cleanup()

    assert closed is False
    assert len(observed.exits) == 1
    assert len(_ended(observed.states)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pane_running", "report_prior_exit"),
    [(True, True), (True, False), (False, False)],
    ids=["client-closes-live", "runner-closes-live", "runner-closes-after-its-own-kill"],
)
async def test_close_without_a_prior_exit_records_ended_without_an_exit_report(
    tmp_path: Path, pane_running: bool, report_prior_exit: bool
) -> None:
    """
    Closing a native terminal ends it without reporting a process exit.

    A runner-initiated close follows the runner's own kill (a session stop), so
    a dead pane there is not an exit the session has to be failed for.
    """
    observed = _Observed(tmp_path, "claude")
    await observed.observe(CLAUDE_NATIVE_TERMINAL_ROLE)
    observed.instance.running = pane_running

    assert await observed.registry.close_terminal(
        _SESSION_ID, observed.terminal_id, report_prior_exit=report_prior_exit
    )

    assert observed.exits == []
    assert [state.state for state in observed.states] == ["live", "ended"]
    assert observed.states[-1].exit_status is None


@pytest.mark.asyncio
async def test_a_replacement_terminal_keeps_the_session_live(tmp_path: Path) -> None:
    """A terminal replaced while the old one closes does not record an ended state."""
    observed = _Observed(tmp_path, "claude")
    await observed.observe(CLAUDE_NATIVE_TERMINAL_ROLE)
    close_started = asyncio.Event()
    finish_close = asyncio.Event()

    async def slow_close() -> None:
        close_started.set()
        await finish_close.wait()

    observed.instance.close = slow_close  # type: ignore[method-assign]
    closing = asyncio.create_task(
        observed.registry.close_terminal(_SESSION_ID, observed.terminal_id)
    )
    await asyncio.wait_for(close_started.wait(), timeout=5.0)
    replacement = make_test_terminal_instance("claude", "main", tmp_path / "replacement")
    observed.seed(replacement)
    await observed.registry.observe_required_terminal(
        _SESSION_ID, "claude", "main", replacement, resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
    )
    finish_close.set()

    assert await asyncio.wait_for(closing, timeout=5.0) is True
    assert [state.state for state in observed.states] == ["live", "live"]


@pytest.mark.asyncio
async def test_a_transferred_terminal_makes_its_new_session_live(tmp_path: Path) -> None:
    """
    A native ``/clear`` moves the live terminal to a successor session.

    The native process still runs, so the source session is not ended, and the
    successor reads live even if it had recorded an earlier end.
    """
    observed = _Observed(tmp_path, "claude")
    await observed.observe(CLAUDE_NATIVE_TERMINAL_ROLE)

    moved = await observed.registry.transfer_terminal(
        _SESSION_ID, "conv_successor", observed.terminal_id
    )

    assert moved is not None
    assert [(state.session_id, state.state) for state in observed.states] == [
        (_SESSION_ID, "live"),
        ("conv_successor", "live"),
    ]


@pytest.mark.asyncio
async def test_auxiliary_terminal_never_records_a_native_state(tmp_path: Path) -> None:
    """Codex's TUI is auxiliary: its app-server owns the session, not the terminal."""
    observed = _Observed(tmp_path, "codex")
    await observed.observe(CODEX_NATIVE_TERMINAL_ROLE, required=False)

    observed.instance.running = False
    assert await observed.registry.close_terminal(
        _SESSION_ID, observed.terminal_id, report_prior_exit=True
    )

    assert observed.states == []
    assert observed.exits == []
