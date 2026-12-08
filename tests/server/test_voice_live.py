"""Contract and failure tests for OpenAI Realtime WebRTC negotiation and sideband delegation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.db.db_models import workspace_scope
from omnigent.runtime import session_stream
from omnigent.server.routes.voice import create_voice_router
from omnigent.server.voice import ALLOW_CLOUD_ENV, OPENAI_API_KEY_ENV
from omnigent.server.voice_live import (
    MAX_CONCURRENT_TOOLS,
    MAX_LIVE_EVENT_QUEUE,
    MAX_LIVE_SESSIONS_ENV,
    VoiceDelegationReceipt,
    VoiceLiveManager,
    build_app_voice_live_manager,
    derive_voice_stable_id,
)
from omnigent.server.voice_stt import VoiceProviderError
from omnigent.stores.user_settings_store import UserSettingsStore


class _FixedUserAuthProvider:
    def __init__(self, user_id: str) -> None:
        self._user_id = user_id

    def get_user_id(self, request: object) -> str:
        del request
        return self._user_id


class _FakeSidebandWs:
    """In-memory async WebSocket stand-in for OpenAI Realtime sideband tests."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.closed = False

    def push(self, payload: dict[str, Any]) -> None:
        self.incoming.put_nowait(json.dumps(payload))

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True
        self.incoming.put_nowait(RuntimeError("closed"))


@pytest.fixture(autouse=True)
def _isolate_voice_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "sk-live-secret-never-leak")
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)
    monkeypatch.delenv(MAX_LIVE_SESSIONS_ENV, raising=False)


async def test_live_webrtc_negotiate_sideband_and_delegation_receipts() -> None:
    """Full live contract: SDP relay, sideband captions, confirmation, idempotency, close."""
    dispatched: list[tuple[str, str, str]] = []
    sideband_holder: list[_FakeSidebandWs] = []
    seen_calls_req: list[tuple[str, str]] = []

    def calls_handler(request: httpx.Request) -> httpx.Response:
        seen_calls_req.append((str(request.url), request.headers.get("authorization", "")))
        return httpx.Response(
            201,
            headers={"Location": "/v1/realtime/calls/rtc_call_42"},
            text="v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=answer\r\n",
        )

    async def fake_ws_connect(
        url: str, headers: dict[str, str], open_timeout: float
    ) -> _FakeSidebandWs:
        del open_timeout
        assert url == "wss://api.openai.com/v1/realtime?call_id=rtc_call_42"
        assert headers["Authorization"] == "Bearer sk-live-secret-never-leak"
        ws = _FakeSidebandWs()
        sideband_holder.append(ws)
        return ws

    async def read_status(
        session_id: str, receipt: VoiceDelegationReceipt | None
    ) -> dict[str, Any]:
        return {
            "target_session_id": session_id,
            "title": "Voice Test Session",
            "status": "running",
            "latest_summary": "Turn finished."
            if receipt and receipt.response_id == "response_one"
            else "Running pytest across server routes.",
        }

    async def dispatch_turn(
        user_id: str | None,
        session_id: str,
        instruction: str,
        idem_key: str,
        auth_headers: Mapping[str, str],
    ) -> dict[str, Any]:
        del user_id, auth_headers
        dispatched.append((session_id, instruction, idem_key))
        return {"queued": True, "item_id": f"item_{len(dispatched)}"}

    manager = VoiceLiveManager(
        read_status=read_status,
        dispatch_turn=dispatch_turn,
        http_client_factory=lambda timeout, verify: httpx.AsyncClient(
            transport=httpx.MockTransport(calls_handler),
            timeout=timeout,
        ),
        ws_connector=fake_ws_connect,
    )

    session = await manager.create_session(
        actor_user_id="alice",
        target_session_id="sess_123",
    )
    assert session.state == "created"

    negotiated = await manager.negotiate_webrtc(
        session.voice_session_id,
        actor_user_id="alice",
        sdp_offer="v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=offer\r\n",
    )
    assert "s=answer" in negotiated["sdp_answer"]
    assert negotiated["sideband_connected"] is True
    assert seen_calls_req == [
        ("https://api.openai.com/v1/realtime/calls", "Bearer sk-live-secret-never-leak")
    ]
    assert len(sideband_holder) == 1
    ws = sideband_holder[0]

    assert session.model == "gpt-realtime-2.1"

    # Duplicate negotiation is rejected instead of leaking a second sideband.
    with pytest.raises(VoiceProviderError) as dup_neg:
        await manager.negotiate_webrtc(
            session.voice_session_id,
            actor_user_id="alice",
            sdp_offer="v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=offer2\r\n",
        )
    assert dup_neg.value.code == "invalid_state"

    # 1. Sideband receives get_session_status tool call and returns bounded status.
    ws.push(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "status": "completed",
                "call_id": "call_status_1",
                "name": "get_session_status",
                "arguments": "{}",
            },
        }
    )
    for _ in range(40):
        if len(ws.sent) >= 2:
            break
        await asyncio.sleep(0.01)
    assert ws.sent[0]["type"] == "conversation.item.create"
    status_output = json.loads(ws.sent[0]["item"]["output"])
    assert status_output["ok"] is True
    assert status_output["status"] == "running"
    assert "Running pytest" in status_output["latest_summary"]

    for event in (
        {
            "type": "response.function_call_arguments.done",
            "call_id": "partial",
            "name": "submit_user_turn",
            "arguments": json.dumps({"instruction": "unfinished"}),
        },
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "status": "incomplete",
                "call_id": "incomplete",
                "name": "submit_user_turn",
                "arguments": json.dumps({"instruction": "unfinished"}),
            },
        },
    ):
        await manager.handle_sideband_event(session, event)
    assert not session.receipts

    # 2. Sideband submits a delegated turn -> parks in pending_confirmation with full instruction.
    verbatim_instruction = "  Run tests and fix failures\n```bash\npytest tests/server\n```"
    ws.push(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "status": "completed",
                "call_id": "call_turn_1",
                "name": "submit_user_turn",
                "arguments": json.dumps(
                    {
                        "instruction": verbatim_instruction,
                        "idempotency_key": "idem-1",
                    }
                ),
            },
        }
    )
    for _ in range(40):
        if session.receipts:
            break
        await asyncio.sleep(0.01)

    assert len(session.receipts) == 1
    receipt = next(iter(session.receipts.values()))
    assert receipt.status == "pending_confirmation"
    assert receipt.to_dict()["instruction"] == verbatim_instruction
    assert dispatched == []

    # Duplicate tool call with same idempotency_key returns existing receipt without re-creating.
    dup = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": verbatim_instruction, "idempotency_key": "idem-1"},
    )
    assert dup["duplicate"] is True
    assert len(session.receipts) == 1

    # 3. Concurrent explicit operator confirmations dispatch exactly once.
    first_confirm, second_confirm = await asyncio.gather(
        manager.confirm_receipt(
            session.voice_session_id, receipt.receipt_id, actor_user_id="alice"
        ),
        manager.confirm_receipt(
            session.voice_session_id, receipt.receipt_id, actor_user_id="alice"
        ),
    )
    assert first_confirm["ok"] is True
    assert second_confirm["ok"] is True
    assert len(dispatched) == 1
    assert dispatched[0] == (
        "sess_123",
        verbatim_instruction,
        derive_voice_stable_id(
            voice_session_id=session.voice_session_id,
            actor_user_id="alice",
            target_session_id="sess_123",
            idempotency_key="idem-1",
        ),
    )

    confirmed_again = await manager.confirm_receipt(
        session.voice_session_id, receipt.receipt_id, actor_user_id="alice"
    )
    assert confirmed_again["duplicate"] is True
    assert len(dispatched) == 1

    # 4. Forbidden tool & voice approval override attempts fail closed.
    forbidden_tool = await manager.execute_delegation(
        session, tool_name="run_shell", arguments={"command": "rm -rf /"}
    )
    assert forbidden_tool["ok"] is False
    assert forbidden_tool["error"] == "forbidden_tool"

    ordinary = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": "Remove auto-approve from the workflow"},
    )
    assert ordinary["status"] == "pending_confirmation"
    for invalid in (None, {}, 123, "  "):
        rejected = await manager.execute_delegation(
            session, tool_name="submit_user_turn", arguments={"instruction": invalid}
        )
        assert rejected["error"] == "invalid_input"
    shell = await manager.execute_delegation(
        session, tool_name="submit_user_turn", arguments={"instruction": "!pwd"}
    )
    assert shell["error"] == "policy_denied"
    conflict = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": "Different instruction", "idempotency_key": "idem-1"},
    )
    assert conflict["error"] == "idempotency_conflict"
    assert len(dispatched) == 1

    with workspace_scope(1), pytest.raises(VoiceProviderError) as other_workspace:
        await manager.get_session(session.voice_session_id, actor_user_id="alice")
    assert other_workspace.value.code == "not_found"

    updates = manager.subscribe_events(session.voice_session_id, actor_user_id="alice")
    await anext(updates)
    session_stream.publish(
        "sess_123",
        {
            "type": "response.completed",
            "response": {"id": "response_one"},
            "input_stable_id": dispatched[0][2],
        },
    )
    update = await asyncio.wait_for(anext(updates), timeout=2)
    assert update["receipt"]["status"] == "completed"
    status = await manager.execute_delegation(
        session, tool_name="get_turn_status", arguments={"receipt_id": receipt.receipt_id}
    )
    assert status["latest_summary"] == "Turn finished."
    other = await manager.execute_delegation(
        session,
        tool_name="get_turn_status",
        arguments={"receipt_id": ordinary["receipt"]["receipt_id"]},
    )
    assert other["latest_summary"] is None
    ws.incoming.put_nowait(ConnectionError("sideband closed"))
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(updates), timeout=2)
    recovered = await manager.get_session(session.voice_session_id, actor_user_id="alice")
    assert recovered.state == "disconnected"
    assert recovered.snapshot()["receipts"] == session.snapshot()["receipts"]
    assert any(
        r["receipt_id"] == ordinary["receipt"]["receipt_id"]
        for r in recovered.snapshot()["receipts"]
    )

    # 5. Another user cannot access or close Alice's voice session.
    with pytest.raises(VoiceProviderError) as exc:
        await manager.get_session(session.voice_session_id, actor_user_id="bob")
    assert exc.value.code == "forbidden"

    # 6. Closing tears down sideband cleanly without disturbing dispatched agent work.
    await manager.close_session(session.voice_session_id, actor_user_id="alice")
    assert ws.closed is True


async def test_live_delegation_uncertain_outcome_marks_receipt_uncertain() -> None:
    """Ambiguous dispatch failures mark receipt 'uncertain' instead of claiming acceptance."""

    async def failing_dispatch(
        user_id: str | None,
        session_id: str,
        instruction: str,
        idem_key: str,
        auth_headers: Mapping[str, str],
    ) -> dict[str, Any]:
        del user_id, session_id, instruction, idem_key, auth_headers
        raise RuntimeError("network reset mid-POST")

    manager = VoiceLiveManager(dispatch_turn=failing_dispatch)
    session = await manager.create_session(actor_user_id="alice", target_session_id="sess_2")
    result = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": "Check CI logs", "idempotency_key": "idem-uncertain"},
    )
    assert result["status"] == "pending_confirmation"
    result = await manager.confirm_receipt(
        session.voice_session_id, result["receipt"]["receipt_id"], actor_user_id="alice"
    )
    assert result["ok"] is False
    assert result["receipt"]["status"] == "uncertain"


def test_live_voice_routes_consent_csrf_capacity_and_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """HTTP voice session routes enforce cloud opt-in, CSRF guards, capacity cap, and cancel."""
    monkeypatch.setenv(MAX_LIVE_SESSIONS_ENV, "1")
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    store = UserSettingsStore(f"sqlite:///{tmp_path / 'settings.db'}")
    manager = VoiceLiveManager()
    app = FastAPI()
    app.include_router(
        create_voice_router(
            server_config={"voice": {"allow_cloud": True}},
            auth_provider=_FixedUserAuthProvider("alice"),
            user_settings_store=store,
            live_manager=manager,
        ),
        prefix="/v1",
    )

    with TestClient(app) as tc:
        # Cloud opt-in is enforced server-side before creating a live session.
        denied = tc.post("/v1/voice/sessions", json={"target_session_id": "sess_a"})
        assert denied.status_code == 403

        # Enable persisted cloud opt-in for alice.
        store.save_voice_settings({"cloud_opt_in": True}, user_id="alice")

        # Non-JSON Content-Type is rejected by the CSRF guard (415).
        bad_ct = tc.post(
            "/v1/voice/sessions",
            content=json.dumps({"target_session_id": "sess_a"}),
            headers={"Content-Type": "text/plain"},
        )
        assert bad_ct.status_code == 415

        first = tc.post("/v1/voice/sessions", json={"target_session_id": "sess_a"})
        assert first.status_code == 201
        vsid = first.json()["voice_session_id"]

        # Second concurrent live session hits capacity cap (429).
        second = tc.post("/v1/voice/sessions", json={"target_session_id": "sess_b"})
        assert second.status_code == 429

        # Untrusted cross-site Origin on confirm/cancel/delete is rejected (403).
        bad_origin = tc.delete(
            f"/v1/voice/sessions/{vsid}", headers={"Origin": "https://evil.example"}
        )
        assert bad_origin.status_code == 403

        # Snapshot works for reconnect without auto-recording.
        snap = tc.get(f"/v1/voice/sessions/{vsid}")
        assert snap.status_code == 200
        assert snap.json()["target_session_id"] == "sess_a"

        store.save_voice_settings({"cloud_opt_in": False}, user_id="alice")
        assert (
            tc.post(f"/v1/voice/sessions/{vsid}/negotiate", json={"sdp": "v=0"}).status_code == 403
        )
        store.save_voice_settings({"cloud_opt_in": True}, user_id="alice")

        # Closing frees the capacity slot.
        closed = tc.delete(f"/v1/voice/sessions/{vsid}")
        assert closed.status_code == 200
        third = tc.post("/v1/voice/sessions", json={"target_session_id": "sess_b"})
        assert third.status_code == 201


async def test_build_app_voice_live_manager_reads_paged_data_live_status_and_hex_stable_id() -> (
    None
):
    """Verify real-store PagedList.data, live_status, and 32-hex stable_id wiring."""

    @dataclass
    class _FakeBlock:
        text: str

    @dataclass
    class _FakeMessageData:
        role: str
        content: list[_FakeBlock]

    @dataclass
    class _FakeItem:
        type: str
        data: _FakeMessageData

    @dataclass
    class _FakePagedList:
        data: list[_FakeItem]

    @dataclass
    class _FakeActivity:
        live_status: str

    @dataclass
    class _FakeConversation:
        title: str

    list_calls: list[tuple[Any, ...]] = []

    class _FakeConversationStore:
        def get_conversation(self, session_id: str) -> _FakeConversation | None:
            return _FakeConversation(title="Backend Fix") if session_id == "sess/1" else None

        def get_session_activity(self, session_ids: list[str]) -> dict[str, _FakeActivity]:
            return {sid: _FakeActivity(live_status="running") for sid in session_ids}

        def list_items(
            self,
            conversation_id: str,
            limit: int = 100,
            after: str | None = None,
            before: str | None = None,
            order: str = "asc",
            type: str | None = None,
        ) -> _FakePagedList:
            list_calls.append((conversation_id, limit, after, before, order, type))
            return _FakePagedList(
                data=[
                    _FakeItem(
                        type="message",
                        data=_FakeMessageData(
                            role="assistant", content=[_FakeBlock(text="All checks green.")]
                        ),
                    )
                ]
            )

    received_events: list[tuple[str, dict[str, Any]]] = []
    app = FastAPI()

    @app.post("/v1/sessions/{session_id:path}/events")
    async def _receive_event(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
        received_events.append((session_id, body))
        if body["data"]["content"][0]["text"] == "deny-me":
            return {"queued": False, "denied": True, "reason": "Blocked by workspace policy"}
        return {"queued": True, "item_id": "item_real_1"}

    manager = build_app_voice_live_manager(
        app=app,
        server_config=None,
        conversation_store=_FakeConversationStore(),
        permission_store=None,
    )
    session = await manager.create_session(
        actor_user_id="alice",
        target_session_id="sess/1",
    )

    status_res = await manager.execute_delegation(
        session, tool_name="get_session_status", arguments={}
    )
    assert status_res["ok"] is True
    assert status_res["status"] == "running"
    assert status_res["latest_summary"] == "All checks green."
    assert status_res["recent_activity"] == ["Note: All checks green."]
    assert status_res["pending_approvals"] == 0
    assert list_calls == [("sess/1", 20, None, None, "desc", None)]

    turn_res = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": "Run tests", "idempotency_key": "call_abc_123"},
    )
    assert turn_res["ok"] is True
    assert not received_events
    await manager.confirm_receipt(
        session.voice_session_id, turn_res["receipt"]["receipt_id"], actor_user_id="alice"
    )
    assert len(received_events) == 1
    sent_session_id, sent_body = received_events[0]
    assert sent_session_id == "sess/1"
    expected_stable_id = derive_voice_stable_id(
        voice_session_id=session.voice_session_id,
        actor_user_id="alice",
        target_session_id="sess/1",
        idempotency_key="call_abc_123",
    )
    assert sent_body["data"]["stable_id"] == expected_stable_id
    assert len(expected_stable_id) == 32
    assert all(ch in "0123456789abcdef" for ch in expected_stable_id)

    denied_res = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": "deny-me", "idempotency_key": "call_deny_1"},
    )
    denied_res = await manager.confirm_receipt(
        session.voice_session_id, denied_res["receipt"]["receipt_id"], actor_user_id="alice"
    )
    assert denied_res["ok"] is False
    assert denied_res["receipt"]["status"] == "denied"
    assert denied_res["receipt"]["summary"] == "Blocked by workspace policy"


@pytest.mark.parametrize(
    "location,answer",
    [
        (None, "v=0\r\ns=answer\r\n"),
        ("/v1/realtime/calls/", "v=0\r\ns=answer\r\n"),
        ("/v1/realtime/calls/rtc_a", '{"id":"rtc_a"}'),
    ],
)
async def test_realtime_requires_call_location_and_sdp(location: str | None, answer: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        headers = {"x-call-id": "rtc_a"}
        if location:
            headers["Location"] = location
        return httpx.Response(201, headers=headers, text=answer)

    async def unexpected_ws(*args: Any) -> Any:
        pytest.fail("No sideband can be attached to an invalid handshake")

    manager = VoiceLiveManager(
        ws_connector=unexpected_ws,
        http_client_factory=lambda *args: httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    session = await manager.create_session(actor_user_id="alice", target_session_id="chat")
    with pytest.raises(VoiceProviderError, match="SDP"):
        await manager.negotiate_webrtc(
            session.voice_session_id, actor_user_id="alice", sdp_offer="v=0\r\ns=offer\r\n"
        )
    assert session.state == "created"


async def test_close_during_sideband_attachment_discards_socket() -> None:
    attaching = asyncio.Event()
    resume = asyncio.Event()
    ws = _FakeSidebandWs()

    async def connect(*args: Any) -> _FakeSidebandWs:
        attaching.set()
        await resume.wait()
        return ws

    manager = VoiceLiveManager(
        ws_connector=connect,
        http_client_factory=lambda *args: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    201,
                    headers={"Location": "/v1/realtime/calls/rtc_a"},
                    text="v=0\r\ns=answer\r\n",
                )
            )
        ),
    )
    session = await manager.create_session(actor_user_id="alice", target_session_id="chat")
    negotiation = asyncio.create_task(
        manager.negotiate_webrtc(
            session.voice_session_id, actor_user_id="alice", sdp_offer="v=0\r\ns=offer\r\n"
        )
    )
    await asyncio.wait_for(attaching.wait(), timeout=2)
    await manager.close_session(session.voice_session_id, actor_user_id="alice")
    resume.set()
    with pytest.raises(VoiceProviderError):
        await negotiation
    assert ws.closed
    assert session.sideband_task is None


async def test_slow_voice_subscriber_recovers_pending_instruction() -> None:
    manager = VoiceLiveManager()
    session = await manager.create_session(actor_user_id="alice", target_session_id="chat")
    stream = manager.subscribe_events(session.voice_session_id, actor_user_id="alice")
    await anext(stream)
    await manager.execute_delegation(
        session, tool_name="submit_user_turn", arguments={"instruction": "  keep this "}
    )
    for _ in range(MAX_LIVE_EVENT_QUEUE):
        session.publish_event("transcript", {"text": "caption"})
    snapshot = await anext(stream)
    assert snapshot["session"]["receipts"][0]["instruction"] == "  keep this "
    await stream.aclose()


async def test_sideband_saturation_returns_busy_without_starting_another_tool() -> None:
    release = asyncio.Event()

    async def status(*args: Any) -> dict[str, Any]:
        await release.wait()
        return {}

    manager = VoiceLiveManager(read_status=status)
    session = await manager.create_session(actor_user_id="alice", target_session_id="chat")
    ws = _FakeSidebandWs()
    session.sideband_ws = ws
    session.state = "active"
    for i in range(MAX_CONCURRENT_TOOLS + 1):
        await manager.handle_sideband_event(
            session,
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "status": "completed",
                    "call_id": str(i),
                    "name": "get_session_status",
                    "arguments": "{}",
                },
            },
            spawn_tools=True,
        )
    assert json.loads(ws.sent[0]["item"]["output"])["error"] == "busy"
    release.set()
    await asyncio.gather(*session.tool_tasks)
    assert len(ws.sent) == 2 * (MAX_CONCURRENT_TOOLS + 1)
    await manager.close_session(session.voice_session_id, actor_user_id="alice")


def test_shared_voice_uses_named_conversation_profile(tmp_path: Path) -> None:
    config = {
        "voice": {
            "profiles": {"team": {"conversation": {"provider": "openai-live", "voice": "ash"}}}
        }
    }
    store = UserSettingsStore(f"sqlite:///{tmp_path / 'settings.db'}")
    store.save_voice_settings({"cloud_opt_in": True}, user_id="alice")
    app = FastAPI()
    app.include_router(
        create_voice_router(
            server_config=config,
            auth_provider=_FixedUserAuthProvider("alice"),
            user_settings_store=store,
        ),
        prefix="/v1",
    )
    with TestClient(app) as client:
        body = {"target_session_id": "chat", "profile": "team"}
        assert (
            client.post("/v1/voice/sessions", json={**body, "voice": "coral"}).status_code == 403
        )
        assert (
            client.post(
                "/v1/voice/sessions", json={**body, "instructions": "Be terse."}
            ).status_code
            == 403
        )
        assert (
            client.post("/v1/voice/sessions", json={"target_session_id": "chat"}).status_code
            == 403
        )
        result = client.post("/v1/voice/sessions", json=body)
        assert result.status_code == 201
        assert result.json()["voice"] == "ash"


async def test_live_progress_breadcrumbs_hangup_benign_cancel_and_policy_revocation(
    tmp_path: Path,
) -> None:
    """In-flight turns report sanitized breadcrumbs; hangup & consent revocation work."""

    @dataclass
    class _ToolData:
        name: str
        arguments: str

    @dataclass
    class _Item:
        id: str
        type: str
        data: Any

    @dataclass
    class _Page:
        data: list[_Item]

    @dataclass
    class _Activity:
        live_status: str
        pending_elicitations_count: int = 1

    @dataclass
    class _Conv:
        title: str = "Fix Voice"

    class _ProgressStore:
        def get_conversation(self, session_id: str) -> _Conv | None:
            return _Conv() if session_id == "sess_prog" else None

        def get_session_activity(self, session_ids: list[str]) -> dict[str, _Activity]:
            return {sid: _Activity(live_status="running") for sid in session_ids}

        def get_item(self, session_id: str, item_id: str) -> _Item | None:
            del session_id
            return _Item(id=item_id, type="message", data=None)

        def list_items(self, *args: Any) -> _Page:
            del args
            return _Page(
                data=[
                    _Item("i1", "function_call", _ToolData("shell", "echo sk-secret-token")),
                    _Item("i2", "function_call", _ToolData("shell", "pytest -q")),
                    _Item("i3", "function_call", _ToolData("Edit", '{"path":"a.py"}')),
                ]
            )

    posted_urls: list[str] = []

    def http_handler(request: httpx.Request) -> httpx.Response:
        posted_urls.append(str(request.url))
        if request.url.path.endswith("/hangup"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            201,
            headers={"Location": "/v1/realtime/calls/rtc_hangup_1"},
            text="v=0\r\ns=answer\r\n",
        )

    ws = _FakeSidebandWs()

    async def fake_ws(url: str, headers: dict[str, str], timeout: float) -> _FakeSidebandWs:
        del url, headers, timeout
        return ws

    app = FastAPI()

    @app.post("/v1/sessions/{session_id:path}/events")
    async def _recv(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
        del session_id, body
        return {"queued": True, "item_id": "anchor_1"}

    manager = build_app_voice_live_manager(
        app=app,
        server_config=None,
        conversation_store=_ProgressStore(),
        permission_store=None,
    )
    manager._http_client_factory = lambda timeout, verify: httpx.AsyncClient(
        transport=httpx.MockTransport(http_handler), timeout=timeout
    )
    manager._ws_connector = fake_ws

    session = await manager.create_session(actor_user_id="alice", target_session_id="sess_prog")
    await manager.negotiate_webrtc(
        session.voice_session_id, actor_user_id="alice", sdp_offer="v=0\r\ns=offer\r\n"
    )

    # Benign response_cancel_not_active is suppressed; real errors emit UI error events.
    stream = manager.subscribe_events(session.voice_session_id, actor_user_id="alice")
    await anext(stream)
    await manager.handle_sideband_event(
        session,
        {
            "type": "error",
            "error": {"code": "response_cancel_not_active", "type": "invalid_request_error"},
        },
    )
    await manager.handle_sideband_event(
        session,
        {"type": "error", "error": {"code": "rate_limit_exceeded", "type": "rate_limit_error"}},
    )
    err_evt = await asyncio.wait_for(anext(stream), timeout=1)
    assert err_evt["type"] == "error"

    submitted = await manager.execute_delegation(
        session, tool_name="submit_user_turn", arguments={"instruction": "Run tests now"}
    )
    assert "instruction" not in submitted["receipt"]
    rid = submitted["receipt"]["receipt_id"]
    await manager.confirm_receipt(session.voice_session_id, rid, actor_user_id="alice")

    # While running (accepted, not completed), get_turn_status returns sanitized breadcrumbs.
    progress = await manager.execute_delegation(
        session, tool_name="get_turn_status", arguments={"receipt_id": rid}
    )
    assert progress["ok"] is True
    assert progress["session_status"] == "running"
    assert progress["pending_approvals"] == 1
    assert progress["steps_since_dispatch"] == 3
    assert progress["recent_activity"] == ["Tool: shell (×2)", "Tool: Edit"]
    assert "sk-secret-token" not in json.dumps(progress)

    # Policy revocation blocks further tool calls and confirmations.
    async def deny_policy(_uid: str | None, _sess: Any) -> None:
        raise VoiceProviderError("policy_denied", "Cloud voice disabled.")

    manager.set_policy_check(deny_policy)
    revoked = await manager.execute_delegation(
        session, tool_name="get_session_status", arguments={}
    )
    assert revoked["ok"] is False
    assert revoked["error"] == "policy_denied"

    await stream.aclose()
    await manager.close_session(session.voice_session_id, actor_user_id="alice")
    assert any(u.endswith("/v1/realtime/calls/rtc_hangup_1/hangup") for u in posted_urls)


def test_live_session_instructions_allow_delegating_merge_replies() -> None:
    """Instructions must allow submit_user_turn for merge/PR replies while gating approvals."""
    from omnigent.server.voice_live import build_live_session_instructions

    prompt = build_live_session_instructions("sess_42")
    assert "sess_42" in prompt
    assert "Always call submit_user_turn" in prompt
    assert "pending_approvals" in prompt
    assert "Never invent UI tabs" in prompt
    assert "Operator style preferences" not in prompt


def test_live_session_instructions_append_bounded_style_addendum() -> None:
    """Custom voice style addendum is sanitized, capped at 500 chars, and appended last."""
    from omnigent.server.voice import MAX_CONVERSATION_INSTRUCTIONS_CHARS
    from omnigent.server.voice_live import build_live_session_instructions

    blank = build_live_session_instructions("sess_42", custom_instructions="   \x00\x07  ")
    assert "Operator style preferences" not in blank

    raw = "  Use British English.\x00 Keep updates to one sentence. " + ("x" * 600)
    prompt = build_live_session_instructions("sess_42", custom_instructions=raw)
    assert prompt.index("Always call submit_user_turn") < prompt.index(
        "Operator style preferences"
    )
    assert "\x00" not in prompt
    addendum = prompt.split("never override the tool or approval rules above): ", 1)[1]
    assert len(addendum) == MAX_CONVERSATION_INSTRUCTIONS_CHARS
    assert addendum.startswith("Use British English. Keep updates to one sentence.")


async def test_live_session_forwards_custom_instructions_to_realtime_negotiate() -> None:
    """create_session(custom_instructions=...) is included in the negotiated Realtime session."""
    captured_bodies: list[bytes] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_bodies.append(req.content)
        return httpx.Response(
            201,
            headers={"Location": "/v1/realtime/calls/rtc_style_1"},
            text="v=0\r\ns=answer\r\n",
        )

    ws = _FakeSidebandWs()

    async def fake_ws(*args: Any) -> _FakeSidebandWs:
        return ws

    manager = VoiceLiveManager(
        ws_connector=fake_ws,
        http_client_factory=lambda *args: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ),
    )
    session = await manager.create_session(
        actor_user_id="alice",
        target_session_id="sess_style",
        custom_instructions="Speak briskly and use UK English.",
    )
    await manager.negotiate_webrtc(
        session.voice_session_id,
        actor_user_id="alice",
        sdp_offer="v=0\r\ns=offer\r\n",
    )
    assert captured_bodies
    payload_text = captured_bodies[0].decode("utf-8", errors="ignore")
    assert "Speak briskly and use UK English." in payload_text
    assert "Always call submit_user_turn" in payload_text
    await manager.close_session(session.voice_session_id, actor_user_id="alice")


async def test_live_adapter_resilience_future_ids_pinning_and_tolerant_events() -> None:
    """Adapter Resilience: future IDs pass through unpinned; pinning & syntax still gate."""
    captured_sessions: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        text = req.content.decode("utf-8", errors="ignore")
        # Extract the JSON part from multipart body.
        marker = "application/json\r\n\r\n"
        if marker in text:
            body_part = text.split(marker, 1)[1].split("\r\n--", 1)[0]
            captured_sessions.append(json.loads(body_part))
        return httpx.Response(
            201,
            headers={"Location": "/v1/realtime/calls/rtc_future_1"},
            text="v=0\r\ns=answer\r\n",
        )

    ws = _FakeSidebandWs()

    async def fake_ws(*args: Any) -> _FakeSidebandWs:
        return ws

    # 1. Unpinned default config allows novel future model & voice IDs (plain and custom voice_*).
    manager = VoiceLiveManager(
        ws_connector=fake_ws,
        http_client_factory=lambda *args: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ),
    )
    for voice_id, expected_wire in [
        ("juniper", "juniper"),
        ("voice_custom_42", {"id": "voice_custom_42"}),
    ]:
        session = await manager.create_session(
            actor_user_id="alice",
            target_session_id="sess_future",
            model="gpt-realtime-2099",
            voice=voice_id,
        )
        await manager.negotiate_webrtc(
            session.voice_session_id,
            actor_user_id="alice",
            sdp_offer="v=0\r\ns=offer\r\n",
        )
        assert captured_sessions[-1]["model"] == "gpt-realtime-2099"
        assert captured_sessions[-1]["audio"]["output"]["voice"] == expected_wire

        # Tolerant reader: unknown upstream events and extra fields never crash sideband handling.
        await manager.handle_sideband_event(
            session,
            {"type": "future.upstream.metric", "unknown_nested": {"v": 2}},
        )
        await manager.handle_sideband_event(session, {"type": "response.done"})
        await manager.close_session(session.voice_session_id, actor_user_id="alice")

    # Syntax-invalid IDs are still rejected even in unpinned mode.
    with pytest.raises(VoiceProviderError) as bad_model:
        await manager.create_session(
            actor_user_id="alice", target_session_id="sess_future", model="../escape"
        )
    assert bad_model.value.code == "model_unavailable"

    with pytest.raises(VoiceProviderError) as bad_voice:
        await manager.create_session(
            actor_user_id="alice", target_session_id="sess_future", voice="../escape"
        )
    assert bad_voice.value.code == "invalid_voice"

    # 2. Explicit admin pinning enforces a strict allowlist.
    pinned = VoiceLiveManager(
        server_config={
            "voice": {
                "providers": {
                    "openai": {"live_models": ["gpt-realtime"], "voices": ["coral"]},
                }
            }
        }
    )
    with pytest.raises(VoiceProviderError) as pinned_model:
        await pinned.create_session(
            actor_user_id="alice",
            target_session_id="sess_future",
            model="gpt-realtime-2099",
        )
    assert pinned_model.value.code == "model_unavailable"

    with pytest.raises(VoiceProviderError) as pinned_voice:
        await pinned.create_session(
            actor_user_id="alice",
            target_session_id="sess_future",
            model="gpt-realtime",
            voice="juniper",
        )
    assert pinned_voice.value.code == "invalid_voice"
