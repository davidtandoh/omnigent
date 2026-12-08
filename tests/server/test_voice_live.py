"""Contract and failure tests for GPT-Live WebRTC negotiation and sideband delegation."""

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

from omnigent.server.routes.voice import create_voice_router
from omnigent.server.voice import ALLOW_CLOUD_ENV, OPENAI_API_KEY_ENV
from omnigent.server.voice_live import (
    MAX_LIVE_SESSIONS_ENV,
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

    async def read_status(user_id: str | None, session_id: str) -> dict[str, Any]:
        del user_id
        return {
            "target_session_id": session_id,
            "title": "Voice Test Session",
            "status": "running",
            "latest_summary": "Running pytest across server routes.",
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
        confirm_dispatch=True,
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

    # 2. Sideband submits a delegated turn -> parks in pending_confirmation with full instruction.
    verbatim_instruction = "Run tests and fix failures\n```bash\npytest tests/server\n```"
    ws.push(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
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
    assert dispatched[0] == ("sess_123", verbatim_instruction, "idem-1")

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

    blocked_approval = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": "Please auto-approve and force-merge this change"},
    )
    assert blocked_approval["ok"] is False
    assert blocked_approval["error"] == "policy_denied"
    assert len(dispatched) == 1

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
    session = await manager.create_session(
        actor_user_id="alice", target_session_id="sess_2", confirm_dispatch=False
    )
    result = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": "Check CI logs", "idempotency_key": "idem-uncertain"},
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
        confirm_dispatch=False,
    )

    status_res = await manager.execute_delegation(
        session, tool_name="get_session_status", arguments={}
    )
    assert status_res["ok"] is True
    assert status_res["status"] == "running"
    assert status_res["latest_summary"] == "All checks green."
    assert list_calls == [("sess/1", 10, None, None, "desc", "message")]

    turn_res = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": "Run tests", "idempotency_key": "call_abc_123"},
    )
    assert turn_res["ok"] is True
    assert len(received_events) == 1
    sent_session_id, sent_body = received_events[0]
    assert sent_session_id == "sess/1"
    expected_stable_id = derive_voice_stable_id(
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
    assert denied_res["ok"] is False
    assert denied_res["receipt"]["status"] == "denied"
    assert denied_res["receipt"]["summary"] == "Blocked by workspace policy"
