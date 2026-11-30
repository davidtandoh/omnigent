"""``POST /v1/sessions/{id}/stop-owner`` asks the owning host and keeps its answer."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.host.frames import (
    CAP_STOP_SESSION_OWNER,
    HostHelloFrame,
    HostStopSessionOwnerFrame,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.host_registry import HostConnection
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from tests.server.helpers import create_test_agent, sent_to_host

_HOST_ID = "51dc949aba31e24ca8f047d6fba31a0d"
_RUNNER_ID = "runner_token_0123456789abcdef0123456789abcdef"
_OWNER = {"pid": 4242, "started_at": 1796030000.25, "pid_ns": "pid:[1]", "boot_id": "boot"}
_ENDED_AT = 1_796_030_868


@pytest.fixture()
def app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """The shared app, wired with a host store so host-bound sessions resolve."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        host_store=HostStore(db_uri),
    )


class _FakeWebSocket:
    """The registry only enqueues frames; nothing is sent on a socket."""

    async def send_text(self, data: str) -> None:
        del data


def _register_host(
    app: FastAPI, db_uri: str, *, capabilities: list[str] | None = None
) -> HostConnection:
    """Connect a fake host that advertises the owner-stop capability."""
    HostStore(db_uri).upsert_on_connect(_HOST_ID, "owner-stop-host", RESERVED_USER_LOCAL)
    return app.state.host_registry.register(
        host_id=_HOST_ID,
        ws=_FakeWebSocket(),  # type: ignore[arg-type]
        hello=HostHelloFrame(
            version="0.1.0-test",
            frame_protocol_version=1,
            name="owner-stop-host",
            capabilities=[CAP_STOP_SESSION_OWNER] if capabilities is None else capabilities,
        ),
        owner=RESERVED_USER_LOCAL,
    )


async def _bound_session(client: httpx.AsyncClient, db_uri: str) -> str:
    """Create a session bound to the host and a runner that is not connected."""
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code in {200, 201}
    session_id = created.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(session_id, _HOST_ID, workspace="/workspace/project")
    assert store.set_runner_id(session_id, _RUNNER_ID)
    store.clear_runner_liveness(_RUNNER_ID)
    return session_id


async def _stop_with_host_answer(
    client: httpx.AsyncClient, conn: HostConnection, session_id: str, answer: dict[str, Any]
) -> httpx.Response:
    """Post the stop and answer the frame the host receives, as the fake host."""
    request = asyncio.ensure_future(client.post(f"/v1/sessions/{session_id}/stop-owner"))
    frame = await sent_to_host(conn, request)
    assert frame == HostStopSessionOwnerFrame(
        request_id=frame.request_id,  # type: ignore[union-attr]
        session_id=session_id,
        runner_id=_RUNNER_ID,
    )
    conn.pending_owner_stops[frame.request_id].set_result(answer)  # type: ignore[union-attr]
    return await request


@pytest.mark.parametrize(
    ("status", "runner", "terminals_stopped"),
    [("stopped", "stopped", 1), ("already_absent", "absent", 0)],
)
async def test_host_result_is_returned_and_recorded_on_the_session(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    status: str,
    runner: str,
    terminals_stopped: int,
) -> None:
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)

    response = await _stop_with_host_answer(
        client,
        conn,
        session_id,
        {
            "status": status,
            "reason": None,
            "ended_at": _ENDED_AT,
            "runner": runner,
            "terminals_stopped": terminals_stopped,
            "terminals_absent": 2,
            "owner": _OWNER,
        },
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "schema_version": 1,
        "session_id": session_id,
        "runner_id": _RUNNER_ID,
        "host_id": _HOST_ID,
        "result": status,
        "reason": None,
        "ended_at": _ENDED_AT,
        "runner": runner,
        "terminals_stopped": terminals_stopped,
        "terminals_absent": 2,
        "owner": _OWNER,
        "surviving_pids": None,
    }
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["native_terminal_state"] == "ended"
    assert snapshot["native_terminal_ended_at"] == _ENDED_AT


async def test_a_stale_running_status_is_settled_once_the_owner_is_proven_gone(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """A runner that died mid-turn left ``running``; no runner remains to end it."""
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)
    SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "running")
    assert (await client.get(f"/v1/sessions/{session_id}")).json()["status"] == "running"

    response = await _stop_with_host_answer(
        client,
        conn,
        session_id,
        {
            "status": "already_absent",
            "reason": None,
            "ended_at": _ENDED_AT,
            "runner": "absent",
            "terminals_stopped": 0,
            "terminals_absent": 0,
            "owner": _OWNER,
        },
    )

    assert response.status_code == 200, response.text[:300]
    assert (await client.get(f"/v1/sessions/{session_id}")).json()["status"] == "idle"


async def test_an_earlier_exit_time_is_kept(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """The stop proves absence later than the exit the runner itself reported."""
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)
    earlier = _ENDED_AT - 600
    assert SqlAlchemyConversationStore(db_uri).set_native_terminal_ended_at(session_id, earlier)

    response = await _stop_with_host_answer(
        client,
        conn,
        session_id,
        {
            "status": "already_absent",
            "reason": None,
            "ended_at": _ENDED_AT,
            "runner": "absent",
            "terminals_stopped": 0,
            "terminals_absent": 0,
            "owner": _OWNER,
        },
    )

    assert response.status_code == 200, response.text
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["native_terminal_ended_at"] == earlier


async def test_host_refusal_is_a_conflict_and_records_nothing(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)

    response = await _stop_with_host_answer(
        client,
        conn,
        session_id,
        {
            "status": "refused",
            "reason": "ownership_unknown",
            "ended_at": None,
            "runner": None,
            "terminals_stopped": None,
            "terminals_absent": None,
            "owner": None,
        },
    )

    assert response.status_code == 409, response.text
    body = response.json()
    assert (body["result"], body["reason"]) == ("refused", "ownership_unknown")
    assert body["ended_at"] is None
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["native_terminal_state"] is None


async def test_incomplete_host_result_is_a_conflict_and_settles_nothing(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """An owned process that outlived the stop leaves no proof to record."""
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)
    SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "running")

    response = await _stop_with_host_answer(
        client,
        conn,
        session_id,
        {
            "status": "incomplete",
            "reason": None,
            "ended_at": None,
            "runner": None,
            "terminals_stopped": None,
            "terminals_absent": None,
            "owner": _OWNER,
            "surviving_pids": [5151],
        },
    )

    assert response.status_code == 409, response.text
    body = response.json()
    assert (body["result"], body["surviving_pids"], body["ended_at"]) == (
        "incomplete",
        [5151],
        None,
    )
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["native_terminal_state"] is None
    assert snapshot["native_terminal_ended_at"] is None
    assert snapshot["status"] == "running"


async def test_unproven_host_result_is_a_conflict_and_settles_nothing(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """A runner whose terminals the host has no record of is not proven gone."""
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)
    SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "running")

    response = await _stop_with_host_answer(
        client,
        conn,
        session_id,
        {
            "status": "unproven",
            "reason": None,
            # Even a stray time from the host is no receipt.
            "ended_at": 1796030868,
            "runner": "stopped",
            "terminals_stopped": None,
            "terminals_absent": None,
            "owner": _OWNER,
            "surviving_pids": None,
        },
    )

    assert response.status_code == 409, response.text
    body = response.json()
    assert (body["result"], body["runner"], body["ended_at"]) == ("unproven", "stopped", None)
    assert body["owner"] == _OWNER
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["native_terminal_state"] is None
    assert snapshot["native_terminal_ended_at"] is None
    assert snapshot["status"] == "running"


async def test_a_malformed_host_result_is_refused(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """A success without an exit time is not a receipt."""
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)

    response = await _stop_with_host_answer(
        client,
        conn,
        session_id,
        {
            "status": "stopped",
            "reason": None,
            "ended_at": None,
            "runner": "stopped",
            "terminals_stopped": 0,
            "terminals_absent": 0,
            "owner": _OWNER,
        },
    )

    assert response.status_code == 409, response.text
    body = response.json()
    assert (body["result"], body["reason"]) == ("refused", "host_unavailable")


async def test_session_without_a_host_runner_is_unknown_ownership(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """No host and runner binding: no host can be asked, so the stop refuses."""
    _register_host(app, db_uri)
    agent = await create_test_agent(client)
    session_id = (await client.post("/v1/sessions", json={"agent_id": agent["id"]})).json()["id"]

    response = await client.post(f"/v1/sessions/{session_id}/stop-owner")

    assert response.status_code == 409, response.text
    body = response.json()
    assert (body["result"], body["reason"]) == ("refused", "ownership_unknown")
    assert (body["runner_id"], body["host_id"]) == (None, None)


async def test_connected_runner_is_refused_without_asking_the_host(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """The operation is for a disconnected session; a live one uses ``stop_session``."""
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)
    SqlAlchemyConversationStore(db_uri).touch_runner_liveness([_RUNNER_ID], int(time.time()))

    response = await client.post(f"/v1/sessions/{session_id}/stop-owner")

    assert response.status_code == 409, response.text
    assert (response.json()["result"], response.json()["reason"]) == (
        "refused",
        "runner_connected",
    )
    assert conn.outbound_queue.empty()


@pytest.mark.parametrize("host", ["offline", "without-capability"])
async def test_host_that_cannot_answer_is_refused(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, host: str
) -> None:
    conn = _register_host(app, db_uri, capabilities=[]) if host != "offline" else None
    session_id = await _bound_session(client, db_uri)

    response = await client.post(f"/v1/sessions/{session_id}/stop-owner")

    assert response.status_code == 409, response.text
    assert (response.json()["result"], response.json()["reason"]) == (
        "refused",
        "host_unavailable",
    )
    assert conn is None or conn.outbound_queue.empty()


async def test_unknown_session_is_not_found(client: httpx.AsyncClient) -> None:
    response = await client.post(f"/v1/sessions/{'0' * 32}/stop-owner")

    assert response.status_code == 404, response.text


def _connected_codex_runner(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, session_id: str, terminals: list[Any] | None
) -> list[str]:
    """Mark *session_id* Codex with a connected runner that lists *terminals*.

    ``None`` makes the runner unreachable. Returns the events the runner
    received; ``host.stop_runner`` must never be sent.
    """
    from omnigent.harness_plugins import CODEX_NATIVE_CODING_AGENT
    from omnigent.server.routes import sessions

    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(session_id, CODEX_NATIVE_CODING_AGENT.presentation_labels)
    store.touch_runner_liveness([_RUNNER_ID], int(time.time()))
    received: list[str] = []

    def runner(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/sessions/{session_id}/resources/terminals":
            return httpx.Response(200, json={"object": "list", "data": terminals})
        if request.url.path == f"/v1/sessions/{session_id}/events":
            received.append(json.loads(request.content)["type"])
            return httpx.Response(204)
        return httpx.Response(404)

    async def runner_client(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient | None:
        if terminals is None:
            return None
        return httpx.AsyncClient(
            transport=httpx.MockTransport(runner), base_url="http://runner.example"
        )

    async def no_host_stop_runner(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("the host's owner stop must stop the runner")

    monkeypatch.setattr(sessions, "_get_runner_client", runner_client)
    monkeypatch.setattr(sessions, "_stop_session_host_runner", no_host_stop_runner)
    return received


def _session_process(*, start_new_session: bool = False) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["sleep", "300"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=start_new_session,
    )


async def test_codex_runner_without_an_open_terminal_is_stopped_and_proven(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """After ``/exit`` closed the last Codex TUI, the app-server still owns the session.

    Its runner stays connected. The runner gets ``stop_session``, then the
    real host owner stop ends the live runner and its app-server group, so
    the receipt is ``stopped``, not ``already_absent``.
    """
    import omnigent.inner.terminal as terminal_mod
    from omnigent.host.connect import HostProcess, _RunnerHandle
    from omnigent.host.identity import HostIdentity
    from omnigent.host.runner_owner import record_owned_process_group, write_runner_owner
    from omnigent.inner._proc import process_create_time
    from omnigent.process_logging import DATA_DIR_ENV_VAR

    data_root = tmp_path / "host-data"
    data_root.mkdir()
    (tmp_path / "terminals").mkdir()
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(data_root))
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path / "terminals")
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)
    received = _connected_codex_runner(monkeypatch, db_uri, session_id, terminals=[])
    server_url = "http://localhost:8000"
    host = HostProcess(
        identity=HostIdentity(host_id=_HOST_ID, name="owner-stop-host"), server_url=server_url
    )
    runner, app_server = _session_process(), _session_process(start_new_session=True)
    try:
        write_runner_owner(
            data_root,
            session_id=session_id,
            runner_id=_RUNNER_ID,
            host_id=_HOST_ID,
            endpoint=server_url,
            harness="codex-native",
            pid=runner.pid,
        )
        assert record_owned_process_group(data_root, _RUNNER_ID, app_server.pid)
        host._runners[_RUNNER_ID] = _RunnerHandle(
            proc=runner,
            log_path=tmp_path / "runner.log",
            session_id=session_id,
            create_time=process_create_time(runner.pid),
        )

        request = asyncio.ensure_future(client.post(f"/v1/sessions/{session_id}/stop-owner"))
        frame = await sent_to_host(conn, request)
        assert isinstance(frame, HostStopSessionOwnerFrame)
        answer = await host._handle_stop_session_owner(frame)
        conn.pending_owner_stops[frame.request_id].set_result(dataclasses.asdict(answer))
        response = await request

        assert response.status_code == 200, response.text
        assert (response.json()["result"], response.json()["runner"]) == ("stopped", "stopped")
        assert received == ["stop_session"]
        assert runner.wait(timeout=5) is not None
        assert app_server.wait(timeout=5) is not None
        assert conn.outbound_queue.empty()
        snapshot = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
        assert snapshot is not None
        assert snapshot.native_terminal_ended_at == response.json()["ended_at"]
    finally:
        host._cleanup_runners()
        for process in (runner, app_server):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize(
    ("terminals", "reason"),
    [
        ([{"id": "terminal_codex_main", "type": "terminal"}], "native_view_attached"),
        (None, "runner_connected"),
    ],
)
async def test_codex_runner_with_an_open_terminal_or_no_answer_is_refused(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    terminals: list[Any] | None,
    reason: str,
) -> None:
    """A TUI still attached to the app-server keeps the session live: nothing is stopped."""
    conn = _register_host(app, db_uri)
    session_id = await _bound_session(client, db_uri)
    received = _connected_codex_runner(monkeypatch, db_uri, session_id, terminals=terminals)

    response = await client.post(f"/v1/sessions/{session_id}/stop-owner")

    assert response.status_code == 409, response.text
    assert (response.json()["result"], response.json()["reason"]) == ("refused", reason)
    assert received == []
    assert conn.outbound_queue.empty()
    snapshot = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert snapshot is not None
    assert snapshot.native_terminal_ended_at is None
