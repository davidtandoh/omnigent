"""GPT-Live WebRTC negotiation and server-side sideband delegation controller.

Implements the full-duplex live conversation architecture from
``designs/provider-neutral-voice.md``:

- Browser exchanges WebRTC audio directly with OpenAI via server-relayed SDP
  negotiation (``POST /v1/realtime/calls``); permanent API keys stay strictly
  on the server.
- Server opens an outbound sideband WebSocket
  (``wss://api.openai.com/v1/realtime?call_id=<call_id>``) to observe
  transcripts and execute narrow, application-owned delegation tools
  (``get_session_status``, ``submit_user_turn``, ``get_turn_status``) with
  re-checked session authorization, explicit dispatch confirmation, and
  idempotent request receipts.
- Voice never becomes a second coding-agent supervisor: closing or interrupting
  speech never cancels a running agent turn, and protected actions retain
  Omnigent's existing visual approval UX.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.voice import (
    PROVIDER_OPENAI_LIVE,
    build_tls_ssl_context,
    load_voice_config,
    sanitize_text_for_speech,
    to_websocket_base_url,
)
from omnigent.server.voice_stt import (
    VoiceProviderError,
    WsConnector,
    classify_provider_error,
    default_ws_connect,
)

_logger = logging.getLogger(__name__)

MAX_LIVE_SESSIONS_ENV = "OMNIGENT_VOICE_MAX_LIVE_SESSIONS"
DEFAULT_MAX_LIVE_SESSIONS = 4
DEFAULT_LIVE_SESSION_TTL_S = 1800.0  # 30 minutes
MAX_LIVE_EVENT_QUEUE = 128
MAX_EVENT_SUBSCRIBERS = 8
MAX_TRANSCRIPT_ITEMS = 32
MAX_HANDLED_TOOL_CALLS = 256
MAX_PARTIAL_TRACKERS = 64
MAX_PARTIAL_CHARS = 8_000
MAX_RECEIPTS_PER_SESSION = 100
MAX_TOTAL_RECEIPTS = 500
MAX_DELEGATED_INSTRUCTION_CHARS = 4_000
MAX_SDP_CHARS = 256 * 1024

ALLOWED_DELEGATION_TOOLS = frozenset({"get_session_status", "submit_user_turn", "get_turn_status"})

# Phrases that look like voice-only attempts to bypass visual approval gates.
_FORBIDDEN_APPROVAL_RE = re.compile(
    r"\b(?:auto[- ]?approve|bypass\s+policy|skip\s+approval|force[- ]?merge)\b",
    re.IGNORECASE,
)

# Callback types injected from the FastAPI app / tests so the live controller
# stays decoupled from HTTP internals while enforcing real session policies.
AuthCheckFn = Callable[[str | None, str, str], Awaitable[None]]
ReadStatusFn = Callable[[str | None, str], Awaitable[dict[str, Any]]]
DispatchTurnFn = Callable[
    [str | None, str, str, str, Mapping[str, str]], Awaitable[dict[str, Any]]
]
HttpClientFactory = Callable[[httpx.Timeout, Any], httpx.AsyncClient]


def max_live_sessions() -> int:
    raw = os.environ.get(MAX_LIVE_SESSIONS_ENV, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_LIVE_SESSIONS
    return value if value > 0 else DEFAULT_MAX_LIVE_SESSIONS


def _default_http_client(timeout: httpx.Timeout, verify: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, verify=verify, follow_redirects=False)


def derive_voice_stable_id(
    *,
    actor_user_id: str | None,
    target_session_id: str,
    idempotency_key: str,
) -> str:
    """Derive a deterministic 32-char lowercase hex stable_id for Omnigent session events."""
    raw = f"voice:{actor_user_id or ''}:{target_session_id}:{idempotency_key}".encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def live_delegation_tools_schema() -> list[dict[str, Any]]:
    """Narrow, application-owned tool definitions advertised to GPT-Live."""
    return [
        {
            "type": "function",
            "name": "get_session_status",
            "description": (
                "Read bounded status and the latest speech-safe summary of the attached "
                "Omnigent coding session."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "submit_user_turn",
            "description": (
                "Delegate a new instruction or follow-up turn to the attached Omnigent coding "
                "session. Never claim work was dispatched until the receipt status is accepted."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "instruction": {
                        "type": "string",
                        "description": "Clear, concise instruction for the coding agent.",
                    },
                    "idempotency_key": {
                        "type": "string",
                        "description": "Optional stable key to prevent duplicate dispatch.",
                    },
                },
                "required": ["instruction"],
                "additionalProperties": False,
            },
        },
        {
            "type": "function",
            "name": "get_turn_status",
            "description": (
                "Check the progress or completion summary of a previously submitted delegation "
                "receipt."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "receipt_id": {
                        "type": "string",
                        "description": "The receipt_id returned by submit_user_turn.",
                    }
                },
                "required": ["receipt_id"],
                "additionalProperties": False,
            },
        },
    ]


def build_live_session_instructions(target_session_id: str) -> str:
    """System guidance keeping GPT-Live strictly a speech frontend, not a supervisor."""
    return (
        "You are Omnigent's live voice interface attached to one authorized coding session "
        f"({target_session_id}). Keep spoken responses concise, clear, and natural for the ear. "
        "Omit raw code blocks, secrets, and long URLs when speaking. "
        "Use get_session_status to check progress, submit_user_turn to delegate new work or "
        "follow-up steering, and get_turn_status to check a delegated request. "
        "Never claim a task was dispatched unless submit_user_turn returns status 'accepted'. "
        "If status is 'pending_confirmation', inform the operator to confirm in the Omnigent UI. "
        "Never attempt to approve merges, deploys, credential changes, or destructive operations "
        "by voice — those always require visual confirmation in Omnigent."
    )


@dataclass
class VoiceDelegationReceipt:
    """In-process idempotent receipt for one voice-delegated session request."""

    receipt_id: str
    idempotency_key: str
    voice_session_id: str
    target_session_id: str
    actor_user_id: str | None
    action: str
    # pending_confirmation | dispatching | accepted | denied | completed | uncertain | cancelled
    status: str
    instruction: str
    message_preview: str
    created_at: float
    updated_at: float
    session_item_id: str | None = None
    summary: str | None = None
    vendor_call_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "idempotency_key": self.idempotency_key,
            "voice_session_id": self.voice_session_id,
            "target_session_id": self.target_session_id,
            "action": self.action,
            "status": self.status,
            "instruction": self.instruction,
            "message_preview": self.message_preview,
            "session_item_id": self.session_item_id,
            "summary": self.summary,
            "created_at": round(self.created_at, 3),
            "updated_at": round(self.updated_at, 3),
        }


@dataclass
class VoiceTranscriptEntry:
    """Bounded normalized transcript item for live UI captions and reconnect context."""

    entry_id: str
    role: str  # user | assistant | system
    text: str
    final: bool
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "role": self.role,
            "text": self.text,
            "final": self.final,
            "timestamp": round(self.timestamp, 3),
        }


@dataclass
class VoiceLiveSession:
    """Server-owned state for one active live voice session."""

    voice_session_id: str
    actor_user_id: str | None
    target_session_id: str
    provider_id: str
    model: str
    voice: str
    confirm_dispatch: bool
    created_at: float
    expires_at: float
    state: str = "created"  # created | negotiating | active | closed
    vendor_call_id: str | None = None
    transcript: deque[VoiceTranscriptEntry] = field(
        default_factory=lambda: deque(maxlen=MAX_TRANSCRIPT_ITEMS)
    )
    receipts: OrderedDict[str, VoiceDelegationReceipt] = field(default_factory=OrderedDict)
    receipt_by_idem: dict[str, str] = field(default_factory=dict)
    handled_tool_calls: OrderedDict[str, None] = field(default_factory=OrderedDict)
    event_queues: set[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=set)
    sideband_ws: Any = None
    sideband_task: asyncio.Task[None] | None = None
    tool_tasks: set[asyncio.Task[None]] = field(default_factory=set, repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    ws_send_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    seq: int = 0
    _partial_user: OrderedDict[str, str] = field(default_factory=OrderedDict)
    _partial_assistant: OrderedDict[str, str] = field(default_factory=OrderedDict)
    _auth_headers: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def expired(self) -> bool:
        return time.monotonic() >= self.expires_at

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def publish_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """Broadcast a normalized event to subscribed UI sockets (non-blocking, bounded)."""
        frame = {
            "type": event_type,
            "voice_session_id": self.voice_session_id,
            "seq": self.next_seq(),
            "timestamp": round(time.time(), 3),
            **payload,
        }
        for queue in list(self.event_queues):
            try:
                queue.put_nowait(frame)
            except asyncio.QueueFull:
                # Drop oldest non-critical event to preserve liveness under slow clients.
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(frame)

    def close_event_streams(self) -> None:
        """Signal all subscribed UI event streams to terminate."""
        for queue in list(self.event_queues):
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(None)
        self.event_queues.clear()

    def snapshot(self) -> dict[str, Any]:
        """Sanitized session snapshot safe to return to the authorized operator."""
        return {
            "voice_session_id": self.voice_session_id,
            "target_session_id": self.target_session_id,
            "provider": self.provider_id,
            "model": self.model,
            "voice": self.voice,
            "state": self.state,
            "confirm_dispatch": self.confirm_dispatch,
            "sideband_connected": self.sideband_ws is not None and self.state == "active",
            "expires_in_s": max(0, int(self.expires_at - time.monotonic())),
            "transcript": [entry.to_dict() for entry in self.transcript],
            "receipts": [receipt.to_dict() for receipt in self.receipts.values()],
        }


def _extract_call_id(response: httpx.Response) -> str | None:
    """Extract OpenAI Realtime WebRTC ``call_id`` from response headers or JSON body."""
    location = response.headers.get("location", "").strip()
    if location:
        tail = location.rstrip("/").rsplit("/", 1)[-1]
        if tail:
            return tail
    header_id = response.headers.get("x-call-id", "").strip()
    if header_id:
        return header_id
    with contextlib.suppress(Exception):
        data = response.json()
        if isinstance(data, dict):
            cid = data.get("call_id") or data.get("id")
            if isinstance(cid, str) and cid.strip():
                return cid.strip()
    return None


def _append_bounded_partial(store: OrderedDict[str, str], item_id: str, delta: str) -> str:
    acc = (store.get(item_id, "") + delta)[:MAX_PARTIAL_CHARS]
    store[item_id] = acc
    store.move_to_end(item_id)
    while len(store) > MAX_PARTIAL_TRACKERS:
        store.popitem(last=False)
    return acc


class VoiceLiveManager:
    """Owns active live voice sessions, WebRTC SDP negotiation, sideband, and receipts."""

    def __init__(
        self,
        *,
        server_config: Mapping[str, Any] | None = None,
        auth_check: AuthCheckFn | None = None,
        read_status: ReadStatusFn | None = None,
        dispatch_turn: DispatchTurnFn | None = None,
        http_client_factory: HttpClientFactory | None = None,
        ws_connector: WsConnector | None = None,
    ) -> None:
        self._server_config = server_config
        self._auth_check = auth_check
        self._read_status = read_status
        self._dispatch_turn = dispatch_turn
        self._http_client_factory = http_client_factory or _default_http_client
        self._ws_connector = ws_connector or default_ws_connect
        self._sessions: dict[str, VoiceLiveSession] = {}
        self._global_receipts: OrderedDict[str, VoiceDelegationReceipt] = OrderedDict()
        self._lock = asyncio.Lock()

    async def _teardown_session(self, session: VoiceLiveSession) -> None:
        session.state = "closed"
        for tool_task in list(session.tool_tasks):
            if not tool_task.done():
                tool_task.cancel()
        for tool_task in list(session.tool_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await tool_task
        session.tool_tasks.clear()
        task = session.sideband_task
        session.sideband_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        ws = session.sideband_ws
        session.sideband_ws = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        session.close_event_streams()

    async def _prune_expired(self) -> None:
        expired_sessions: list[VoiceLiveSession] = []
        for sid in list(self._sessions):
            sess = self._sessions[sid]
            if sess.expired or sess.state == "closed":
                self._sessions.pop(sid, None)
                expired_sessions.append(sess)
        for sess in expired_sessions:
            await self._teardown_session(sess)

    def _record_global_receipt(self, receipt: VoiceDelegationReceipt) -> None:
        self._global_receipts[receipt.receipt_id] = receipt
        while len(self._global_receipts) > MAX_TOTAL_RECEIPTS:
            self._global_receipts.popitem(last=False)

    async def create_session(
        self,
        *,
        actor_user_id: str | None,
        target_session_id: str,
        model: str | None = None,
        voice: str | None = None,
        confirm_dispatch: bool = True,
        auth_headers: Mapping[str, str] | None = None,
    ) -> VoiceLiveSession:
        """Create an authorized, session-bound live voice session."""
        cfg = load_voice_config(self._server_config)
        if cfg.openai is None:
            raise VoiceProviderError("provider_disabled", "OpenAI voice provider is unavailable.")
        disabled = cfg.openai.disabled_reason(
            voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud
        )
        if disabled is not None:
            raise VoiceProviderError(disabled, f"OpenAI live conversation unavailable: {disabled}")
        api_key, cred_source = await asyncio.to_thread(cfg.openai.credential)
        if not api_key:
            code = "credential_unavailable" if cred_source == "unavailable" else "api_key_missing"
            raise VoiceProviderError(code, "OpenAI API key is not configured on the server.")

        chosen_model = (model or "").strip() or (cfg.openai.default_live_model or "gpt-live-1.1")
        if cfg.openai.live_models and chosen_model not in cfg.openai.live_models:
            raise VoiceProviderError(
                "model_unavailable",
                f"Live model {chosen_model!r} is not enabled on this server.",
            )
        chosen_voice = (voice or "").strip() or cfg.openai.default_voice
        allowed_voices = {v.id for v in cfg.openai.voices}
        if allowed_voices and chosen_voice not in allowed_voices:
            raise VoiceProviderError(
                "invalid_voice", f"Voice {chosen_voice!r} is not enabled on this server."
            )

        if self._auth_check is not None:
            await self._auth_check(actor_user_id, target_session_id, "read")

        async with self._lock:
            await self._prune_expired()
            active_count = sum(1 for s in self._sessions.values() if s.state != "closed")
            if active_count >= max_live_sessions():
                raise VoiceProviderError(
                    "capacity_reached",
                    "Too many concurrent live voice sessions; close an active session first.",
                )

            now = time.monotonic()
            session = VoiceLiveSession(
                voice_session_id=f"vs_{uuid.uuid4().hex[:16]}",
                actor_user_id=actor_user_id,
                target_session_id=target_session_id,
                provider_id=PROVIDER_OPENAI_LIVE,
                model=chosen_model,
                voice=chosen_voice,
                confirm_dispatch=confirm_dispatch,
                created_at=now,
                expires_at=now + DEFAULT_LIVE_SESSION_TTL_S,
                _auth_headers=dict(auth_headers or {}),
            )
            self._sessions[session.voice_session_id] = session
            return session

    async def get_session(
        self,
        voice_session_id: str,
        *,
        actor_user_id: str | None,
        require_level: str = "read",
    ) -> VoiceLiveSession:
        """Look up a live session and recheck actor + target session authorization."""
        session = self._sessions.get(voice_session_id)
        if session is None or session.expired or session.state == "closed":
            if session is not None and session.expired:
                self._sessions.pop(voice_session_id, None)
                await self._teardown_session(session)
            raise VoiceProviderError("not_found", "Voice session not found or expired.")
        if session.actor_user_id != actor_user_id:
            raise VoiceProviderError("forbidden", "Not authorized for this voice session.")
        if self._auth_check is not None:
            await self._auth_check(actor_user_id, session.target_session_id, require_level)
        return session

    async def negotiate_webrtc(
        self,
        voice_session_id: str,
        *,
        actor_user_id: str | None,
        sdp_offer: str,
    ) -> dict[str, Any]:
        """Relay WebRTC SDP offer to OpenAI ``POST /v1/realtime/calls`` and attach sideband."""
        session = await self.get_session(
            voice_session_id, actor_user_id=actor_user_id, require_level="read"
        )
        if not sdp_offer or len(sdp_offer) > MAX_SDP_CHARS or "v=0" not in sdp_offer:
            raise VoiceProviderError("invalid_sdp", "Invalid WebRTC SDP offer.")

        async with session.lock:
            if session.state != "created":
                raise VoiceProviderError(
                    "invalid_state",
                    f"Voice session cannot negotiate from state {session.state!r}.",
                )
            cfg = load_voice_config(self._server_config)
            if cfg.openai is None:
                raise VoiceProviderError(
                    "provider_disabled", "OpenAI voice provider is unavailable."
                )
            api_key, cred_source = await asyncio.to_thread(cfg.openai.credential)
            if not api_key:
                code = "credential_unavailable" if cred_source == "unavailable" else "auth_failed"
                raise VoiceProviderError(code, "OpenAI API key is not configured on the server.")

            session.state = "negotiating"
            session_config = {
                "type": "realtime",
                "model": session.model,
                "instructions": build_live_session_instructions(session.target_session_id),
                "audio": {
                    "input": {
                        "transcription": {"model": cfg.openai.default_stt_model},
                    },
                    "output": {
                        "voice": session.voice,
                    },
                },
                "tools": live_delegation_tools_schema(),
                "tool_choice": "auto",
            }

            url = f"{cfg.openai.base_url.rstrip('/')}/v1/realtime/calls"
            verify = build_tls_ssl_context(url)
            timeout = httpx.Timeout(connect=cfg.openai.timeout_s, read=20.0, write=15.0, pool=10.0)
            client = self._http_client_factory(timeout, verify)
            try:
                response = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={
                        "sdp": (None, sdp_offer, "application/sdp"),
                        "session": (None, json.dumps(session_config), "application/json"),
                    },
                )
            except httpx.TimeoutException as exc:
                session.state = "created"
                raise VoiceProviderError(
                    "timeout", "Timed out negotiating OpenAI live WebRTC session."
                ) from exc
            except Exception as exc:
                session.state = "created"
                raise VoiceProviderError(
                    "connection_failed", "Could not reach OpenAI live WebRTC endpoint."
                ) from exc
            finally:
                await client.aclose()

            if response.status_code >= 400:
                session.state = "created"
                vendor_code: str | None = None
                vendor_type: str | None = None
                with contextlib.suppress(Exception):
                    body = response.json()
                    if isinstance(body, dict) and isinstance(body.get("error"), dict):
                        vendor_code = str(body["error"].get("code") or "")
                        vendor_type = str(body["error"].get("type") or "")
                code, message = classify_provider_error(
                    provider="openai",
                    status_code=response.status_code,
                    vendor_code=vendor_code,
                    vendor_type=vendor_type,
                )
                raise VoiceProviderError(code, message)

            sdp_answer = response.text.strip()
            if not sdp_answer:
                session.state = "created"
                raise VoiceProviderError(
                    "provider_error", "OpenAI returned an empty WebRTC SDP answer."
                )

            call_id = _extract_call_id(response)
            session.vendor_call_id = call_id
            session.state = "active"
            session.publish_event(
                "connection_state", {"state": "active", "sideband_pending": call_id is not None}
            )

            # Open server-side sideband control WebSocket when call_id is present.
            if call_id:
                await self._attach_sideband(session, cfg.openai.base_url, api_key, call_id)

            return {
                "voice_session_id": session.voice_session_id,
                "sdp_answer": sdp_answer,
                "sideband_connected": session.sideband_ws is not None,
            }

    async def _attach_sideband(
        self,
        session: VoiceLiveSession,
        base_url: str,
        api_key: str,
        call_id: str,
    ) -> None:
        ws_base = to_websocket_base_url(base_url)
        ws_url = f"{ws_base}/v1/realtime?{urlencode({'call_id': call_id})}"
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            ws = await self._ws_connector(ws_url, headers, 10.0)
        except Exception:  # noqa: BLE001 - WebRTC media still works; surface sideband failure cleanly
            _logger.warning(
                "voice sideband connect failed for voice_session_id=%s",
                session.voice_session_id,
            )
            session.publish_event(
                "error",
                {
                    "code": "sideband_unavailable",
                    "message": "Server sideband delegation channel could not attach.",
                },
            )
            return

        session.sideband_ws = ws
        session.publish_event("connection_state", {"state": "active", "sideband_connected": True})
        session.sideband_task = asyncio.create_task(
            self._sideband_loop(session, ws),
            name=f"omnigent-voice-sideband-{session.voice_session_id}",
        )

    async def _sideband_loop(self, session: VoiceLiveSession, ws: Any) -> None:
        try:
            while session.state == "active" and not session.expired:
                raw = await ws.recv()
                if session.state != "active":
                    return
                if not isinstance(raw, str):
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                await self.handle_sideband_event(session, event, spawn_tools=True)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - sideband drop closes cleanly without killing coding agent
            if session.state == "active":
                session.publish_event(
                    "connection_state",
                    {"state": "active", "sideband_connected": False},
                )
        finally:
            session.sideband_ws = None
            with contextlib.suppress(Exception):
                await ws.close()

    def _spawn_tool_task(
        self,
        session: VoiceLiveSession,
        *,
        call_id: str,
        name: str,
        raw_args: str,
    ) -> None:
        async def _runner() -> None:
            try:
                await self._handle_tool_call(
                    session, call_id=call_id, name=name, raw_args=raw_args
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep sideband loop alive on unexpected tool error
                _logger.warning(
                    "voice sideband tool task failed for voice_session_id=%s",
                    session.voice_session_id,
                )

        task = asyncio.create_task(
            _runner(),
            name=f"omnigent-voice-tool-{session.voice_session_id}-{call_id or 'call'}",
        )
        session.tool_tasks.add(task)
        task.add_done_callback(session.tool_tasks.discard)

    async def handle_sideband_event(
        self,
        session: VoiceLiveSession,
        event: Mapping[str, Any],
        *,
        spawn_tools: bool = False,
    ) -> None:
        """Process one vendor sideband event: normalize captions or execute delegation."""
        if session.state == "closed":
            return
        etype = str(event.get("type", ""))

        if etype == "conversation.item.input_audio_transcription.delta":
            item_id = str(event.get("item_id") or "user")
            delta = str(event.get("delta") or "")
            if delta:
                acc = _append_bounded_partial(session._partial_user, item_id, delta)
                session.publish_event(
                    "transcript",
                    {"entry_id": item_id, "role": "user", "text": acc.strip(), "final": False},
                )
            return

        if etype == "conversation.item.input_audio_transcription.completed":
            item_id = str(event.get("item_id") or f"u_{uuid.uuid4().hex[:8]}")
            text = str(event.get("transcript") or "").strip()
            session._partial_user.pop(item_id, None)
            if text:
                entry = VoiceTranscriptEntry(
                    entry_id=item_id, role="user", text=text, final=True, timestamp=time.time()
                )
                session.transcript.append(entry)
                session.publish_event("transcript", entry.to_dict())
            return

        if etype == "response.output_audio_transcript.delta":
            item_id = str(event.get("item_id") or "assistant")
            delta = str(event.get("delta") or "")
            if delta:
                acc = _append_bounded_partial(session._partial_assistant, item_id, delta)
                session.publish_event(
                    "transcript",
                    {
                        "entry_id": item_id,
                        "role": "assistant",
                        "text": acc.strip(),
                        "final": False,
                    },
                )
            return

        if etype == "response.output_audio_transcript.done":
            item_id = str(event.get("item_id") or f"a_{uuid.uuid4().hex[:8]}")
            text = str(event.get("transcript") or "").strip()
            session._partial_assistant.pop(item_id, None)
            if text:
                entry = VoiceTranscriptEntry(
                    entry_id=item_id,
                    role="assistant",
                    text=text,
                    final=True,
                    timestamp=time.time(),
                )
                session.transcript.append(entry)
                session.publish_event("transcript", entry.to_dict())
            return

        if etype == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, Mapping) and item.get("type") == "function_call":
                call_id = str(item.get("call_id") or "")
                name = str(item.get("name") or "")
                raw_args = str(item.get("arguments") or "{}")
                if spawn_tools:
                    self._spawn_tool_task(session, call_id=call_id, name=name, raw_args=raw_args)
                else:
                    await self._handle_tool_call(
                        session, call_id=call_id, name=name, raw_args=raw_args
                    )
            return

        if etype == "response.function_call_arguments.done":
            call_id = str(event.get("call_id") or "")
            name = str(event.get("name") or "")
            raw_args = str(event.get("arguments") or "{}")
            if spawn_tools:
                self._spawn_tool_task(session, call_id=call_id, name=name, raw_args=raw_args)
            else:
                await self._handle_tool_call(
                    session, call_id=call_id, name=name, raw_args=raw_args
                )

    async def _handle_tool_call(
        self,
        session: VoiceLiveSession,
        *,
        call_id: str,
        name: str,
        raw_args: str,
    ) -> dict[str, Any]:
        if call_id:
            if call_id in session.handled_tool_calls:
                return {"duplicate": True}
            session.handled_tool_calls[call_id] = None
            while len(session.handled_tool_calls) > MAX_HANDLED_TOOL_CALLS:
                session.handled_tool_calls.popitem(last=False)

        try:
            args = json.loads(raw_args) if raw_args else {}
        except ValueError:
            args = {}
        if not isinstance(args, dict):
            args = {}

        result = await self.execute_delegation(
            session,
            tool_name=name,
            arguments=args,
            vendor_call_id=call_id or None,
        )
        await self._send_sideband_tool_result(session, call_id=call_id, result=result)
        return result

    async def _send_sideband_tool_result(
        self,
        session: VoiceLiveSession,
        *,
        call_id: str,
        result: dict[str, Any],
    ) -> None:
        ws = session.sideband_ws
        if ws is None or session.state != "active" or not call_id:
            return
        async with session.ws_send_lock:
            ws = session.sideband_ws
            if ws is None or session.state != "active":
                return
            with contextlib.suppress(Exception):
                await ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.create",
                            "item": {
                                "type": "function_call_output",
                                "call_id": call_id,
                                "output": json.dumps(result),
                            },
                        }
                    )
                )
                await ws.send(json.dumps({"type": "response.create"}))

    async def execute_delegation(
        self,
        session: VoiceLiveSession,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        vendor_call_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute one validated server-owned delegation request with auth & receipts."""
        if tool_name not in ALLOWED_DELEGATION_TOOLS:
            session.publish_event(
                "delegation_denied",
                {"tool": tool_name, "reason": "Tool is not allowed for voice delegation."},
            )
            return {
                "ok": False,
                "error": "forbidden_tool",
                "message": "That action is not permitted through voice.",
            }

        if tool_name == "get_session_status":
            try:
                if self._auth_check is not None:
                    await self._auth_check(
                        session.actor_user_id, session.target_session_id, "read"
                    )
                if self._read_status is None:
                    return {"ok": True, "status": "idle", "summary": "Session status unavailable."}
                status_data = await self._read_status(
                    session.actor_user_id, session.target_session_id
                )
                return {"ok": True, **status_data}
            except Exception:  # noqa: BLE001 - fail closed with safe message
                return {
                    "ok": False,
                    "error": "authorization_or_status_failed",
                    "message": "Could not read session status.",
                }

        if tool_name == "get_turn_status":
            receipt_id = str(arguments.get("receipt_id") or "").strip()
            receipt = session.receipts.get(receipt_id)
            if receipt is None:
                return {"ok": False, "error": "not_found", "message": "Unknown receipt_id."}
            try:
                if self._auth_check is not None:
                    await self._auth_check(
                        session.actor_user_id, session.target_session_id, "read"
                    )
                live_status = (
                    await self._read_status(session.actor_user_id, session.target_session_id)
                    if self._read_status is not None
                    else {}
                )
            except Exception:  # noqa: BLE001
                return {"ok": False, "error": "forbidden", "message": "Access denied."}
            return {
                "ok": True,
                "receipt": receipt.to_dict(),
                "session_status": live_status.get("status", "unknown"),
                "latest_summary": live_status.get("latest_summary"),
            }

        # tool_name == "submit_user_turn"
        instruction = str(arguments.get("instruction") or "").strip()
        if not instruction:
            return {
                "ok": False,
                "error": "invalid_input",
                "message": "Instruction cannot be empty.",
            }
        if len(instruction) > MAX_DELEGATED_INSTRUCTION_CHARS:
            return {
                "ok": False,
                "error": "invalid_input",
                "message": "Instruction exceeds maximum length.",
            }
        if _FORBIDDEN_APPROVAL_RE.search(instruction):
            session.publish_event(
                "delegation_denied",
                {
                    "tool": tool_name,
                    "reason": "Voice cannot override policies or approve protected actions.",
                },
            )
            return {
                "ok": False,
                "error": "policy_denied",
                "message": "Protected approvals and policy overrides require visual confirmation.",
            }

        try:
            if self._auth_check is not None:
                await self._auth_check(session.actor_user_id, session.target_session_id, "edit")
        except Exception:  # noqa: BLE001
            return {
                "ok": False,
                "error": "forbidden",
                "message": "You do not have edit access to this session.",
            }

        idem_raw = str(arguments.get("idempotency_key") or "").strip()
        idem_key = (
            idem_raw[:128] if idem_raw else (vendor_call_id or f"turn_{uuid.uuid4().hex[:12]}")
        )

        async with session.lock:
            existing_id = session.receipt_by_idem.get(idem_key)
            if existing_id is not None and existing_id in session.receipts:
                existing = session.receipts[existing_id]
                return {
                    "ok": True,
                    "duplicate": True,
                    "receipt": existing.to_dict(),
                }

            now = time.time()
            receipt = VoiceDelegationReceipt(
                receipt_id=f"rcpt_{uuid.uuid4().hex[:12]}",
                idempotency_key=idem_key,
                voice_session_id=session.voice_session_id,
                target_session_id=session.target_session_id,
                actor_user_id=session.actor_user_id,
                action="submit_user_turn",
                status="pending_confirmation" if session.confirm_dispatch else "dispatching",
                instruction=instruction,
                message_preview=sanitize_text_for_speech(instruction)[:240],
                created_at=now,
                updated_at=now,
                vendor_call_id=vendor_call_id,
            )
            session.receipts[receipt.receipt_id] = receipt
            session.receipt_by_idem[idem_key] = receipt.receipt_id
            while len(session.receipts) > MAX_RECEIPTS_PER_SESSION:
                dropped_id, dropped = session.receipts.popitem(last=False)
                if session.receipt_by_idem.get(dropped.idempotency_key) == dropped_id:
                    session.receipt_by_idem.pop(dropped.idempotency_key, None)
            self._record_global_receipt(receipt)

            if session.confirm_dispatch:
                session.publish_event(
                    "delegation_confirmation_required",
                    {"receipt": receipt.to_dict()},
                )
                return {
                    "ok": True,
                    "status": "pending_confirmation",
                    "receipt": receipt.to_dict(),
                    "message": (
                        "Waiting for explicit operator confirmation in the Omnigent UI before "
                        "dispatching this instruction."
                    ),
                }

        return await self._dispatch_receipt(session, receipt)

    async def confirm_receipt(
        self,
        voice_session_id: str,
        receipt_id: str,
        *,
        actor_user_id: str | None,
        auth_headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Explicitly confirm and dispatch a ``pending_confirmation`` receipt."""
        session = await self.get_session(
            voice_session_id, actor_user_id=actor_user_id, require_level="edit"
        )
        async with session.lock:
            if auth_headers:
                session._auth_headers = dict(auth_headers)
            receipt = session.receipts.get(receipt_id)
            if receipt is None:
                raise VoiceProviderError("not_found", "Delegation receipt not found.")
            if receipt.status == "accepted":
                return {"ok": True, "duplicate": True, "receipt": receipt.to_dict()}
            if receipt.status == "dispatching":
                return {"ok": True, "duplicate": True, "receipt": receipt.to_dict()}
            if receipt.status != "pending_confirmation":
                raise VoiceProviderError(
                    "invalid_state",
                    f"Receipt cannot be confirmed from status {receipt.status!r}.",
                )
            receipt.status = "dispatching"
            receipt.updated_at = time.time()

        result = await self._dispatch_receipt(session, receipt)
        # Notify active GPT-Live sideband that the operator confirmed and the turn was dispatched.
        if session.sideband_ws is not None and session.state == "active":
            notice = (
                f"[System notice] Operator confirmed receipt {receipt.receipt_id}. "
                f"Dispatch status: {receipt.status}."
            )
            async with session.ws_send_lock:
                ws = session.sideband_ws
                if ws is not None and session.state == "active":
                    with contextlib.suppress(Exception):
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "conversation.item.create",
                                    "item": {
                                        "type": "message",
                                        "role": "user",
                                        "content": [{"type": "input_text", "text": notice}],
                                    },
                                }
                            )
                        )
        return result

    async def cancel_receipt(
        self,
        voice_session_id: str,
        receipt_id: str,
        *,
        actor_user_id: str | None,
    ) -> dict[str, Any]:
        """Cancel a ``pending_confirmation`` receipt without dispatching."""
        session = await self.get_session(
            voice_session_id, actor_user_id=actor_user_id, require_level="read"
        )
        async with session.lock:
            receipt = session.receipts.get(receipt_id)
            if receipt is None:
                raise VoiceProviderError("not_found", "Delegation receipt not found.")
            if receipt.status != "pending_confirmation":
                raise VoiceProviderError(
                    "invalid_state",
                    f"Receipt cannot be cancelled from status {receipt.status!r}.",
                )
            receipt.status = "cancelled"
            receipt.updated_at = time.time()
            receipt.summary = "Cancelled by operator before dispatch."
            payload = receipt.to_dict()
        session.publish_event("delegation_receipt_updated", {"receipt": payload})
        return {"ok": True, "receipt": payload}

    async def _dispatch_receipt(
        self,
        session: VoiceLiveSession,
        receipt: VoiceDelegationReceipt,
    ) -> dict[str, Any]:
        if self._dispatch_turn is None:
            receipt.status = "denied"
            receipt.summary = "Session dispatch is not wired on this server."
            receipt.updated_at = time.time()
            session.publish_event("delegation_receipt_updated", {"receipt": receipt.to_dict()})
            return {"ok": False, "receipt": receipt.to_dict(), "message": receipt.summary}

        try:
            ack = await self._dispatch_turn(
                session.actor_user_id,
                session.target_session_id,
                receipt.instruction,
                receipt.idempotency_key,
                session._auth_headers,
            )
        except Exception:  # noqa: BLE001 - ambiguous write failure must not blindly retry
            receipt.status = "uncertain"
            receipt.summary = (
                "Dispatch outcome was uncertain. Check the session transcript before retrying."
            )
            receipt.updated_at = time.time()
            session.publish_event("delegation_receipt_updated", {"receipt": receipt.to_dict()})
            return {"ok": False, "receipt": receipt.to_dict(), "message": receipt.summary}

        if ack.get("denied"):
            receipt.status = "denied"
            receipt.summary = str(
                ack.get("reason") or ack.get("message") or "Denied by session policy."
            )
            receipt.updated_at = time.time()
            session.publish_event("delegation_receipt_updated", {"receipt": receipt.to_dict()})
            return {"ok": False, "receipt": receipt.to_dict(), "message": receipt.summary}

        receipt.status = "accepted"
        item_id = ack.get("item_id")
        receipt.session_item_id = str(item_id) if isinstance(item_id, str) else None
        receipt.summary = "Dispatched to the coding session."
        receipt.updated_at = time.time()
        session.publish_event("delegation_receipt_updated", {"receipt": receipt.to_dict()})
        return {
            "ok": True,
            "status": "accepted",
            "receipt": receipt.to_dict(),
            "message": "Dispatched to the coding agent. It will work in the background.",
        }

    async def subscribe_events(
        self,
        voice_session_id: str,
        *,
        actor_user_id: str | None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield normalized live voice events for an authorized operator UI socket."""
        session = await self.get_session(
            voice_session_id, actor_user_id=actor_user_id, require_level="read"
        )
        if len(session.event_queues) >= MAX_EVENT_SUBSCRIBERS:
            raise VoiceProviderError(
                "capacity_reached", "Too many active event subscribers for this voice session."
            )
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=MAX_LIVE_EVENT_QUEUE)
        session.event_queues.add(queue)
        try:
            yield {"type": "snapshot", "session": session.snapshot()}
            while True:
                item = await queue.get()
                if item is None:
                    return
                yield item
        finally:
            session.event_queues.discard(queue)

    async def close_session(
        self,
        voice_session_id: str,
        *,
        actor_user_id: str | None,
    ) -> dict[str, Any]:
        """Close the voice session and sideband without interrupting any running coding turn."""
        session = await self.get_session(
            voice_session_id, actor_user_id=actor_user_id, require_level="read"
        )
        self._sessions.pop(voice_session_id, None)
        await self._teardown_session(session)
        return {"closed": True, "voice_session_id": voice_session_id}


_FORWARDED_AUTH_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "x-forwarded-email",
        "x-forwarded-user",
        "x-forwarded-preferred-username",
    }
)


def extract_auth_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Capture only identity headers needed to replay an authorized turn via ASGI."""
    allowed = set(_FORWARDED_AUTH_HEADERS)
    custom_header = os.environ.get("OMNIGENT_AUTH_HEADER", "").strip().lower()
    if custom_header:
        allowed.add(custom_header)
    return {k: v for k, v in headers.items() if k.lower() in allowed and isinstance(v, str) and v}


def _extract_item_text(item: Any) -> str:
    data = getattr(item, "data", None)
    content = getattr(data, "content", None)
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
            elif isinstance(block, Mapping) and isinstance(block.get("text"), str):
                parts.append(str(block["text"]).strip())
        return "\n".join(p for p in parts if p)
    return ""


def build_app_voice_live_manager(
    *,
    app: Any,
    server_config: Mapping[str, Any] | None,
    conversation_store: Any,
    permission_store: Any,
) -> VoiceLiveManager:
    """Wire :class:`VoiceLiveManager` onto Omnigent's real stores and session event route."""
    from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
    from omnigent.server.routes._auth_helpers import require_access
    from omnigent.server.ws_origin import OMNIGENT_INTERNAL_WS_ORIGIN

    async def _auth_check(actor_user_id: str | None, target_session_id: str, level: str) -> None:
        if not target_session_id or target_session_id.startswith("temp:"):
            raise VoiceProviderError("not_found", "Target session not found.")
        required = LEVEL_EDIT if level == "edit" else LEVEL_READ
        try:
            await require_access(
                actor_user_id,
                target_session_id,
                required,
                permission_store,
                conversation_store,
            )
        except OmnigentError as exc:
            if exc.code == ErrorCode.FORBIDDEN:
                raise VoiceProviderError(
                    "forbidden", "Not authorized for the target coding session."
                ) from exc
            raise VoiceProviderError("not_found", "Target session not found.") from exc
        if permission_store is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, target_session_id)
            if conv is None:
                raise VoiceProviderError("not_found", "Target session not found.")

    async def _read_status(actor_user_id: str | None, target_session_id: str) -> dict[str, Any]:
        del actor_user_id
        conv = await asyncio.to_thread(conversation_store.get_conversation, target_session_id)
        if conv is None:
            raise VoiceProviderError("not_found", "Target session not found.")
        activity_map = await asyncio.to_thread(
            conversation_store.get_session_activity, [target_session_id]
        )
        activity = activity_map.get(target_session_id)
        items_page = await asyncio.to_thread(
            conversation_store.list_items, target_session_id, 10, None, None, "desc", "message"
        )
        latest_summary: str | None = None
        items = getattr(items_page, "data", None)
        if items is None:
            items = getattr(items_page, "items", None)
        for item in items or []:
            if getattr(item, "type", None) != "message":
                continue
            role = getattr(getattr(item, "data", None), "role", None)
            if role == "assistant":
                raw_text = _extract_item_text(item)
                if raw_text:
                    latest_summary = sanitize_text_for_speech(raw_text)[:500]
                    break
        status_label = getattr(activity, "live_status", None) or "idle"
        return {
            "target_session_id": target_session_id,
            "title": getattr(conv, "title", None) or target_session_id,
            "status": str(status_label),
            "latest_summary": latest_summary,
        }

    async def _dispatch_turn(
        actor_user_id: str | None,
        target_session_id: str,
        instruction: str,
        idempotency_key: str,
        auth_headers: Mapping[str, str],
    ) -> dict[str, Any]:
        stable_id = derive_voice_stable_id(
            actor_user_id=actor_user_id,
            target_session_id=target_session_id,
            idempotency_key=idempotency_key,
        )
        headers = {
            "Content-Type": "application/json",
            "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
            **dict(auth_headers),
        }
        payload = {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": instruction}],
                "stable_id": stable_id,
            },
        }
        encoded_session = quote(target_session_id, safe="")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://omnigent.local", timeout=20.0
        ) as client:
            resp = await client.post(
                f"/v1/sessions/{encoded_session}/events",
                headers=headers,
                json=payload,
            )
        if resp.status_code >= 400:
            detail = "Session rejected the delegated turn."
            with contextlib.suppress(Exception):
                body = resp.json()
                if isinstance(body, dict):
                    if isinstance(body.get("reason"), str):
                        detail = body["reason"]
                    elif isinstance(body.get("detail"), str):
                        detail = body["detail"]
                    elif isinstance(body.get("error"), dict) and isinstance(
                        body["error"].get("message"), str
                    ):
                        detail = body["error"]["message"]
            return {"denied": True, "reason": detail, "message": detail}
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {"queued": True}

    return VoiceLiveManager(
        server_config=server_config,
        auth_check=_auth_check,
        read_status=_read_status,
        dispatch_turn=_dispatch_turn,
    )
