"""Stop, or prove absent, a disconnected session's runner through its owning host.

The server only routes the request. The host that launched the runner holds
the owner record and is the one authority on what that runner owns; see
:mod:`omnigent.host.runner_owner`.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from omnigent.host.frames import (
    CAP_STOP_SESSION_OWNER,
    HostStopSessionOwnerFrame,
    encode_host_frame,
)
from omnigent.server.schemas import SessionOwnerStopResponse
from omnigent.stores.conversation_store import runner_seen_is_fresh

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.server.host_registry import HostRegistry
    from omnigent.stores.conversation_store import ConversationStore

# The host stops a runner (SIGTERM, then SIGKILL) and ends its terminals
# before it answers; each of those waits is bounded on the host.
OWNER_STOP_TIMEOUT_S = 45.0


def refused_owner_stop(conv: Conversation, reason: str) -> SessionOwnerStopResponse:
    return SessionOwnerStopResponse(
        session_id=conv.id,
        runner_id=conv.runner_id,
        host_id=conv.host_id,
        result="refused",
        reason=reason,
    )


async def _ask_host(
    host_registry: HostRegistry, conv: Conversation, runner_id: str, host_id: str
) -> dict[str, Any] | None:
    """Send ``host.stop_session_owner`` and return the host's answer, if any."""
    conn = host_registry.get(host_id)
    if conn is None or CAP_STOP_SESSION_OWNER not in conn.hello.capabilities:
        return None
    request_id = secrets.token_hex(8)
    future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    conn.pending_owner_stops[request_id] = future
    try:
        host_registry.send_text(
            conn,
            encode_host_frame(
                HostStopSessionOwnerFrame(
                    request_id=request_id, session_id=conv.id, runner_id=runner_id
                )
            ),
        )
        return await asyncio.wait_for(future, timeout=OWNER_STOP_TIMEOUT_S)
    except (ConnectionError, TimeoutError):
        return None
    finally:
        conn.pending_owner_stops.pop(request_id, None)


async def stop_session_owner(
    conv: Conversation,
    *,
    owns_runner: bool,
    conversation_store: ConversationStore,
    host_registry: HostRegistry | None,
    stop_connected_runner: (
        Callable[
            [Callable[[], Awaitable[SessionOwnerStopResponse]]],
            Awaitable[SessionOwnerStopResponse],
        ]
        | None
    ) = None,
) -> SessionOwnerStopResponse:
    """
    Ask the session's host to stop, or prove absent, the session's runner.

    Refuses without contacting the host when the session has no host and
    runner binding of its own, or while its runner is still connected and
    no *stop_connected_runner* applies. A receipt is recorded as the
    session's native-terminal ended state, unless the runner already
    reported an earlier exit. An ``incomplete`` or
    ``unproven`` answer is not a receipt and records nothing.

    :param conv: The caller's owner-gated session row.
    :param owns_runner: Whether this session owns the runner it is bound to;
        a sub-agent on its parent's runner does not.
    :param conversation_store: Store that keeps the ended state.
    :param host_registry: Live host tunnels on this replica, if wired.
    :param stop_connected_runner: Runs the host's owner stop, which it is
        given, for a still-connected runner whose native owner may stop, or
        returns the refusal that keeps the runner running.
    :returns: The host's receipt, an ``incomplete`` result naming the owned
        processes still running, an ``unproven`` result, or a named refusal.
    """
    if not conv.host_id or not conv.runner_id or not owns_runner:
        return refused_owner_stop(conv, "ownership_unknown")
    if runner_seen_is_fresh(conv.runner_last_seen):
        if stop_connected_runner is None:
            return refused_owner_stop(conv, "runner_connected")
        return await stop_connected_runner(
            lambda: _stop_through_host(conv, conversation_store, host_registry)
        )
    return await _stop_through_host(conv, conversation_store, host_registry)


async def _stop_through_host(
    conv: Conversation,
    conversation_store: ConversationStore,
    host_registry: HostRegistry | None,
) -> SessionOwnerStopResponse:
    """Ask the host for the owner stop and record a receipt on the session."""
    assert conv.host_id is not None and conv.runner_id is not None
    answer = (
        await _ask_host(host_registry, conv, conv.runner_id, conv.host_id)
        if host_registry is not None
        else None
    )
    if answer is None:
        return refused_owner_stop(conv, "host_unavailable")
    if answer.get("status") == "refused":
        reason = answer.get("reason")
        return refused_owner_stop(
            conv, reason if isinstance(reason, str) and reason else "host_unavailable"
        )
    if answer.get("status") == "incomplete":
        try:
            incomplete = SessionOwnerStopResponse(
                session_id=conv.id,
                runner_id=conv.runner_id,
                host_id=conv.host_id,
                result="incomplete",
                owner=answer.get("owner"),
                surviving_pids=answer.get("surviving_pids"),
            )
        except ValueError:
            return refused_owner_stop(conv, "host_unavailable")
        return (
            incomplete
            if incomplete.surviving_pids
            else refused_owner_stop(conv, "host_unavailable")
        )
    if answer.get("status") == "unproven":
        try:
            return SessionOwnerStopResponse(
                session_id=conv.id,
                runner_id=conv.runner_id,
                host_id=conv.host_id,
                result="unproven",
                runner=answer.get("runner"),
                owner=answer.get("owner"),
            )
        except ValueError:
            return refused_owner_stop(conv, "host_unavailable")
    try:
        receipt = SessionOwnerStopResponse(
            session_id=conv.id,
            runner_id=conv.runner_id,
            host_id=conv.host_id,
            result=answer.get("status"),
            ended_at=answer.get("ended_at"),
            runner=answer.get("runner"),
            terminals_stopped=answer.get("terminals_stopped"),
            terminals_absent=answer.get("terminals_absent"),
            owner=answer.get("owner"),
        )
    except ValueError:
        return refused_owner_stop(conv, "host_unavailable")
    if receipt.result not in ("stopped", "already_absent") or receipt.ended_at is None:
        # A success that names no time is not a receipt.
        return refused_owner_stop(conv, "host_unavailable")
    if conv.native_terminal_ended_at is None:
        await asyncio.to_thread(
            conversation_store.set_native_terminal_ended_at, conv.id, receipt.ended_at
        )
    return receipt
