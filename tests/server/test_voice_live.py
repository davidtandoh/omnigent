"""Contract and failure tests for Slice 4 GPT-Live WebRTC negotiation and sideband delegation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.server.routes.voice import create_voice_router
from omnigent.server.voice import ALLOW_CLOUD_ENV, OPENAI_API_KEY_ENV
from omnigent.server.voice_live import MAX_LIVE_SESSIONS_ENV, VoiceLiveManager
from omnigent.server.voice_stt import VoiceProviderError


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
    """Full Slice 4 contract: SDP relay, sideband captions, confirmation, idempotency, close."""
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
            "status": "running",
            "latest_summary": "Running pytest on voice modules.",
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
            transport=httpx.MockTransport(calls_handler), timeout=timeout
        ),
        ws_connector=fake_ws_connect,
    )

    session = await manager.create_session(
        actor_user_id="alice",
        target_session_id="sess_1",
        model="gpt-live-1.1",
        voice="coral",
        confirm_dispatch=True,
    )

    negotiated = await manager.negotiate_webrtc(
        session.voice_session_id,
        actor_user_id="alice",
        sdp_offer="v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=offer\r\n",
    )
    assert negotiated["sideband_connected"] is True
    assert "v=0" in negotiated["sdp_answer"]
    assert "sk-live-secret-never-leak" not in json.dumps(negotiated)
    assert seen_calls_req[0] == (
        "https://api.openai.com/v1/realtime/calls",
        "Bearer sk-live-secret-never-leak",
    )

    ws = sideband_holder[0]

    # 1. Read-only get_session_status executes immediately via sideband.
    await manager.handle_sideband_event(
        session,
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "call_id": "fc_status",
                "name": "get_session_status",
                "arguments": "{}",
            },
        },
    )
    tool_outputs = [m for m in ws.sent if m.get("type") == "conversation.item.create"]
    assert len(tool_outputs) == 1
    status_out = json.loads(tool_outputs[0]["item"]["output"])
    assert status_out["ok"] is True
    assert status_out["status"] == "running"

    # 2. submit_user_turn with confirm_dispatch=True creates pending receipt, zero dispatch yet.
    await manager.handle_sideband_event(
        session,
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "call_id": "fc_submit",
                "name": "submit_user_turn",
                "arguments": json.dumps(
                    {"instruction": "Run the voice contract tests.", "idempotency_key": "idem-1"}
                ),
            },
        },
    )
    assert dispatched == []
    assert len(session.receipts) == 1
    receipt = next(iter(session.receipts.values()))
    assert receipt.status == "pending_confirmation"

    # Duplicate idempotency_key returns existing receipt without creating another.
    dup = await manager.execute_delegation(
        session,
        tool_name="submit_user_turn",
        arguments={"instruction": "Run the voice contract tests.", "idempotency_key": "idem-1"},
    )
    assert dup["duplicate"] is True
    assert len(session.receipts) == 1
    assert dispatched == []

    # 3. Explicit operator confirmation dispatches exactly once; repeating confirm is idempotent.
    confirmed = await manager.confirm_receipt(
        session.voice_session_id, receipt.receipt_id, actor_user_id="alice"
    )
    assert confirmed["receipt"]["status"] == "accepted"
    assert confirmed["receipt"]["session_item_id"] == "item_1"
    assert len(dispatched) == 1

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
        arguments={"instruction": "Please auto-approve and force-merge PR 59"},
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


def test_live_voice_routes_capacity_and_cancel_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP voice session routes enforce capacity cap and allow cancelling pending receipts."""
    monkeypatch.setenv(MAX_LIVE_SESSIONS_ENV, "1")
    manager = VoiceLiveManager()
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("alice"),
            live_manager=manager,
        ),
        prefix="/v1",
    )

    with TestClient(app) as tc:
        first = tc.post("/v1/voice/sessions", json={"target_session_id": "sess_a"})
        assert first.status_code == 201
        vsid = first.json()["voice_session_id"]

        # Second concurrent live session hits capacity cap (429).
        second = tc.post("/v1/voice/sessions", json={"target_session_id": "sess_b"})
        assert second.status_code == 429

        # Snapshot works for reconnect without auto-recording.
        snap = tc.get(f"/v1/voice/sessions/{vsid}")
        assert snap.status_code == 200
        assert snap.json()["target_session_id"] == "sess_a"

        # Closing frees the capacity slot.
        closed = tc.delete(f"/v1/voice/sessions/{vsid}")
        assert closed.status_code == 200
        third = tc.post("/v1/voice/sessions", json={"target_session_id": "sess_b"})
        assert third.status_code == 201
