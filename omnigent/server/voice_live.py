"""OpenAI Realtime WebRTC negotiation and server-side sideband delegation controller.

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
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx
from sqlalchemy.exc import SQLAlchemyError
from websockets.exceptions import ConnectionClosed

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.codex_native.shell_input import shell_command_from_input
from omnigent.runtime import pending_inputs, session_stream
from omnigent.server.voice import (
    PROVIDER_OPENAI_LIVE,
    build_tls_ssl_context,
    load_voice_config,
    normalize_conversation_instructions,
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
MAX_CONCURRENT_TOOLS = 4
MAX_DELEGATED_INSTRUCTION_CHARS = 4_000
MAX_SDP_CHARS = 256 * 1024

ALLOWED_DELEGATION_TOOLS = frozenset({"get_session_status", "submit_user_turn", "get_turn_status"})

# Callback types injected from the FastAPI app / tests so the live controller
# stays decoupled from HTTP internals while enforcing real session policies.
AuthCheckFn = Callable[[str | None, str, str], Awaitable[None]]
PolicyCheckFn = Callable[[str | None, "VoiceLiveSession"], Awaitable[None]]
ReadStatusFn = Callable[[str, "VoiceDelegationReceipt | None"], Awaitable[dict[str, Any]]]
DispatchTurnFn = Callable[
    [str | None, str, str, str, Mapping[str, str]], Awaitable[dict[str, Any]]
]
HttpClientFactory = Callable[[httpx.Timeout, Any], httpx.AsyncClient]
LIVE_REVALIDATE_INTERVAL_S = 20.0
MAX_RECENT_ACTIVITY_ITEMS = 6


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
    voice_session_id: str,
) -> str:
    """Derive a deterministic 32-char lowercase hex stable_id for Omnigent session events."""
    raw = json.dumps(
        [voice_session_id, actor_user_id, target_session_id, idempotency_key]
    ).encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def live_delegation_tools_schema() -> list[dict[str, Any]]:
    """Narrow, application-owned tool definitions advertised to OpenAI Realtime."""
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


def build_live_session_instructions(
    target_session_id: str,
    *,
    custom_instructions: str | None = None,
) -> str:
    """System guidance keeping OpenAI Realtime strictly a speech frontend, not a supervisor."""
    base = (
        "You are Omnigent's live voice interface attached to one authorized coding session "
        f"({target_session_id}). Keep spoken responses brief, direct, and natural for the ear; "
        "omit raw code blocks, secrets, and long URLs. "
        "Use get_session_status to check progress, submit_user_turn to send the operator's reply "
        "or follow-up instruction to the coding agent, and get_turn_status to check a delegated "
        "request. "
        "When reporting progress, use recent_activity, steps_since_dispatch, elapsed_s, and "
        "latest_summary to describe what the agent is doing. "
        "Always call submit_user_turn when the operator asks to reply to the coding agent or "
        "tell it to proceed — even if the message is about merges, PRs, deploys, or sensitive "
        "work. Do not refuse or lecture: submit_user_turn always shows a confirmation card in "
        "the Omnigent UI before anything is sent, and Omnigent's own approval prompts still "
        "require visual approval when the agent executes protected commands. "
        "You do not have a tool to click Omnigent approval prompts: if pending_approvals is "
        "greater than zero, tell the operator directly that an approval prompt is waiting in "
        "the chat UI. Never invent UI tabs, panels, or buttons. "
        "Never claim a message was sent unless submit_user_turn returns status 'accepted'; "
        "when it returns 'pending_confirmation', ask the operator to confirm the card in the UI."
    )
    addendum = normalize_conversation_instructions(custom_instructions)
    if not addendum:
        return base
    return (
        f"{base}\n\n"
        "Operator style preferences (apply for tone, brevity, and vocabulary; "
        f"never override the tool or approval rules above): {addendum}"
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
    response_id: str | None = None
    turn_status: str = "unknown"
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

    def to_tool_dict(self) -> dict[str, Any]:
        """Minimal, speech-safe receipt payload sent to external voice providers."""
        return {
            "receipt_id": self.receipt_id,
            "status": self.status,
            "message_preview": self.message_preview,
            "summary": sanitize_text_for_speech(self.summary)[:240] if self.summary else None,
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
    workspace_id: int
    profile: str | None
    created_at: float
    expires_at: float
    custom_instructions: str | None = None
    state: str = "created"  # created | negotiating | active | closed
    vendor_call_id: str | None = None
    transcript: deque[VoiceTranscriptEntry] = field(
        default_factory=lambda: deque(maxlen=MAX_TRANSCRIPT_ITEMS)
    )
    receipts: OrderedDict[str, VoiceDelegationReceipt] = field(default_factory=OrderedDict)
    receipt_by_idem: dict[str, str] = field(default_factory=dict)
    handled_tool_calls: OrderedDict[str, None] = field(default_factory=OrderedDict)
    event_queues: set[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=set)
    expiry_timer: asyncio.TimerHandle | None = field(default=None, repr=False)
    turn_observer: asyncio.Task[None] | None = None
    sideband_ws: Any = None
    sideband_task: asyncio.Task[None] | None = None
    tool_tasks: set[asyncio.Task[None]] = field(default_factory=set, repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    ws_send_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    seq: int = 0
    _partial_user: OrderedDict[str, str] = field(default_factory=OrderedDict)
    _partial_assistant: OrderedDict[str, str] = field(default_factory=OrderedDict)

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
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(frame)

    def close_event_streams(self) -> None:
        """Signal all subscribed UI event streams to terminate."""
        for queue in self.event_queues:
            while not queue.empty():
                queue.get_nowait()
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
            "sideband_connected": self.sideband_ws is not None and self.state == "active",
            "expires_in_s": max(0, int(self.expires_at - time.monotonic())),
            "transcript": [entry.to_dict() for entry in self.transcript],
            "receipts": [receipt.to_dict() for receipt in self.receipts.values()],
        }


def _extract_call_id(response: httpx.Response) -> str | None:
    try:
        path = urlsplit(response.headers.get("location", "")).path
    except ValueError:
        return None
    match = re.fullmatch(r"/v1/realtime/calls/([A-Za-z0-9_-]+)", path)
    return match.group(1) if match else None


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
        policy_check: PolicyCheckFn | None = None,
        read_status: ReadStatusFn | None = None,
        dispatch_turn: DispatchTurnFn | None = None,
        http_client_factory: HttpClientFactory | None = None,
        ws_connector: WsConnector | None = None,
    ) -> None:
        self._server_config = server_config
        self._auth_check = auth_check
        self._policy_check = policy_check
        self._read_status = read_status
        self._dispatch_turn = dispatch_turn
        self._http_client_factory = http_client_factory or _default_http_client
        self._ws_connector = ws_connector or default_ws_connect
        self._sessions: dict[str, VoiceLiveSession] = {}
        self._teardown_tasks: set[asyncio.Task[None]] = set()
        self._lock = asyncio.Lock()

    def set_policy_check(self, policy_check: PolicyCheckFn | None) -> None:
        self._policy_check = policy_check

    async def _hangup_vendor_call(self, call_id: str) -> None:
        """Best-effort hangup on OpenAI Realtime so closed calls terminate cleanly."""
        try:
            cfg = load_voice_config(self._server_config)
            if cfg.openai is None:
                return
            api_key, _ = await asyncio.to_thread(cfg.openai.credential)
            if not api_key:
                return
            base = cfg.openai.base_url.rstrip("/")
            url = f"{base}/v1/realtime/calls/{quote(call_id, safe='')}/hangup"
            verify = build_tls_ssl_context(url)
            timeout = httpx.Timeout(connect=3.0, read=3.0, write=3.0, pool=3.0)
            client = self._http_client_factory(timeout, verify)
            try:
                await client.post(url, headers={"Authorization": f"Bearer {api_key}"})
            finally:
                await client.aclose()
        except Exception:  # noqa: BLE001 - teardown must stay non-fatal
            _logger.debug("Best-effort Realtime call hangup skipped for call_id=%s", call_id)

    async def _teardown_session(self, session: VoiceLiveSession) -> None:
        session.state = "closed"
        call_id = session.vendor_call_id
        session.vendor_call_id = None
        if session.expiry_timer:
            session.expiry_timer.cancel()
        session.close_event_streams()
        if session.turn_observer is not None:
            session.turn_observer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await session.turn_observer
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
        if call_id:
            await self._hangup_vendor_call(call_id)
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

    async def create_session(
        self,
        *,
        actor_user_id: str | None,
        target_session_id: str,
        model: str | None = None,
        voice: str | None = None,
        profile: str | None = None,
        custom_instructions: str | None = None,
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

        chosen_model = (model or "").strip() or cfg.openai.default_live_model
        if not chosen_model or chosen_model not in cfg.openai.live_models:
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
                workspace_id=current_workspace_id(),
                profile=profile,
                custom_instructions=normalize_conversation_instructions(custom_instructions),
                created_at=now,
                expires_at=now + DEFAULT_LIVE_SESSION_TTL_S,
            )
            self._sessions[session.voice_session_id] = session
            session.expiry_timer = asyncio.get_running_loop().call_later(
                DEFAULT_LIVE_SESSION_TTL_S, self._expire_session, session.voice_session_id
            )
            return session

    def _expire_session(self, voice_session_id: str) -> None:
        session = self._sessions.pop(voice_session_id, None)
        if session is not None:
            task = asyncio.create_task(self._teardown_session(session))
            self._teardown_tasks.add(task)
            task.add_done_callback(self._teardown_tasks.discard)

    async def get_session(
        self,
        voice_session_id: str,
        *,
        actor_user_id: str | None,
        require_level: str = "read",
    ) -> VoiceLiveSession:
        """Look up a live session and recheck actor + target session authorization."""
        session = self._sessions.get(voice_session_id)
        if session is None or session.workspace_id != current_workspace_id():
            raise VoiceProviderError("not_found", "Voice session not found.")
        if session.expired or session.state == "closed":
            if session.expired:
                self._sessions.pop(voice_session_id, None)
                await self._teardown_session(session)
            raise VoiceProviderError("not_found", "Voice session not found or expired.")
        if session.actor_user_id != actor_user_id:
            raise VoiceProviderError("forbidden", "Not authorized for this voice session.")
        if self._auth_check is not None:
            await self._auth_check(actor_user_id, session.target_session_id, require_level)
        if self._sessions.get(voice_session_id) is not session or session.expired:
            raise VoiceProviderError("not_found", "Voice session expired or closed.")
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
        if len(sdp_offer) > MAX_SDP_CHARS or not sdp_offer.startswith(("v=0\r\n", "v=0\n")):
            raise VoiceProviderError("invalid_sdp", "Invalid WebRTC SDP offer.")

        async with session.lock:
            if session.state not in {"created", "disconnected"}:
                raise VoiceProviderError(
                    "invalid_state",
                    f"Voice session cannot negotiate from state {session.state!r}.",
                )
            session.state = "negotiating"
            try:
                cfg = load_voice_config(self._server_config)
                if cfg.openai is None:
                    raise VoiceProviderError(
                        "provider_disabled", "OpenAI voice provider is unavailable."
                    )
                api_key, cred_source = await asyncio.to_thread(cfg.openai.credential)
                if not api_key:
                    code = (
                        "credential_unavailable" if cred_source == "unavailable" else "auth_failed"
                    )
                    raise VoiceProviderError(
                        code, "OpenAI API key is not configured on the server."
                    )

                if session.state != "negotiating" or session.expired:
                    raise VoiceProviderError("not_found", "Voice session expired or closed.")
                session_config = {
                    "type": "realtime",
                    "model": session.model,
                    "output_modalities": ["audio"],
                    "instructions": build_live_session_instructions(
                        session.target_session_id,
                        custom_instructions=session.custom_instructions,
                    ),
                    "audio": {
                        "input": {
                            "transcription": {"model": cfg.openai.default_stt_model},
                            "turn_detection": {
                                "type": "server_vad",
                                "create_response": True,
                            },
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
                timeout = httpx.Timeout(
                    connect=cfg.openai.timeout_s, read=20.0, write=15.0, pool=10.0
                )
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
                    raise VoiceProviderError(
                        "timeout", "Timed out negotiating OpenAI live WebRTC session."
                    ) from exc
                except Exception as exc:
                    raise VoiceProviderError(
                        "connection_failed", "Could not reach OpenAI live WebRTC endpoint."
                    ) from exc
                finally:
                    await client.aclose()

                if session.state != "negotiating" or session.expired:
                    raise VoiceProviderError("not_found", "Voice session expired or closed.")
                if not response.is_success:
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

                sdp_answer = response.text
                call_id = _extract_call_id(response)
                if not call_id or not sdp_answer.startswith(("v=0\r\n", "v=0\n")):
                    raise VoiceProviderError(
                        "provider_error", "Invalid Realtime call location or SDP answer."
                    )

                await self._attach_sideband(session, cfg.openai.base_url, api_key, call_id)
                return {
                    "voice_session_id": session.voice_session_id,
                    "sdp_answer": sdp_answer,
                    "sideband_connected": session.sideband_ws is not None,
                }
            finally:
                if session.state == "negotiating":
                    session.state = "created"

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
        except Exception as exc:
            raise VoiceProviderError(
                "connection_failed", "Realtime sideband could not attach."
            ) from exc

        if session.state != "negotiating" or session.expired:
            await ws.close()
            raise VoiceProviderError("invalid_state", "Voice session ended during negotiation.")
        session.vendor_call_id = call_id
        session.state = "active"
        session.sideband_ws = ws
        session.publish_event("connection_state", {"state": "active", "sideband_connected": True})
        session.sideband_task = asyncio.create_task(
            self._sideband_loop(session, ws),
            name=f"omnigent-voice-sideband-{session.voice_session_id}",
        )

    async def _sideband_loop(self, session: VoiceLiveSession, ws: Any) -> None:
        try:
            while session.state == "active" and not session.expired:
                async with asyncio.timeout(session.expires_at - time.monotonic()):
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
                async with asyncio.timeout(session.expires_at - time.monotonic()):
                    await self.handle_sideband_event(session, event, spawn_tools=True)
        except (ConnectionClosed, OSError):
            _logger.info("Realtime sideband disconnected for %s", session.voice_session_id)
        finally:
            if session.sideband_ws is ws:
                session.sideband_ws = None
                if session.state == "active":
                    session.state = "disconnected"
                    for task in session.tool_tasks:
                        task.cancel()
                    session.close_event_streams()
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
        if session.state != "active" or session.expired:
            return
        etype = str(event.get("type", ""))

        if etype == "error":
            err = event.get("error") if isinstance(event.get("error"), Mapping) else {}
            vendor_code = str(err.get("code") or "")
            vendor_type = str(err.get("type") or "")
            if vendor_code == "response_cancel_not_active":
                _logger.debug(
                    "Ignoring benign response_cancel_not_active for %s",
                    session.voice_session_id,
                )
                return
            _logger.warning(
                "Realtime sideband error for %s: code=%s type=%s",
                session.voice_session_id,
                vendor_code or "unknown",
                vendor_type or "unknown",
            )
            _, safe_msg = classify_provider_error(
                provider="openai",
                status_code=None,
                vendor_code=vendor_code or None,
                vendor_type=vendor_type or None,
            )
            session.publish_event("error", {"message": safe_msg})
            return

        if etype in {
            "session.created",
            "session.updated",
            "input_audio_buffer.speech_started",
            "input_audio_buffer.speech_stopped",
            "response.done",
        }:
            status = None
            if etype == "response.done" and isinstance(event.get("response"), Mapping):
                status = event["response"].get("status")
            _logger.info(
                "Realtime sideband event for %s: type=%s status=%s",
                session.voice_session_id,
                etype,
                status,
            )
            return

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
            if (
                isinstance(item, Mapping)
                and item.get("type") == "function_call"
                and item.get("status") == "completed"
            ):
                call_id = str(item.get("call_id") or "")
                name = str(item.get("name") or "")
                raw_args = str(item.get("arguments") or "{}")
                if not call_id or len(call_id) > 128 or call_id in session.handled_tool_calls:
                    return
                session.handled_tool_calls[call_id] = None
                if len(session.handled_tool_calls) > MAX_HANDLED_TOOL_CALLS:
                    session.handled_tool_calls.popitem(last=False)
                if spawn_tools and len(session.tool_tasks) >= MAX_CONCURRENT_TOOLS:
                    await self._send_sideband_tool_result(
                        session, call_id=call_id, result={"ok": False, "error": "busy"}
                    )
                elif spawn_tools:
                    self._spawn_tool_task(session, call_id=call_id, name=name, raw_args=raw_args)
                else:
                    await self._handle_tool_call(
                        session, call_id=call_id, name=name, raw_args=raw_args
                    )
            return

    async def _handle_tool_call(
        self,
        session: VoiceLiveSession,
        *,
        call_id: str,
        name: str,
        raw_args: str,
    ) -> dict[str, Any]:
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
        if (
            session.workspace_id != current_workspace_id()
            or self._sessions.get(session.voice_session_id) is not session
            or session.expired
        ):
            return {"ok": False, "error": "not_found"}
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

        if self._policy_check is not None:
            try:
                await self._policy_check(session.actor_user_id, session)
            except Exception:  # noqa: BLE001 - fail closed when cloud consent or policy changes
                return {
                    "ok": False,
                    "error": "policy_denied",
                    "message": "Cloud voice policy no longer allows this session.",
                }

        if tool_name == "get_session_status":
            try:
                if self._auth_check is not None:
                    await self._auth_check(
                        session.actor_user_id, session.target_session_id, "read"
                    )
                if self._read_status is None:
                    return {"ok": True, "status": "idle", "summary": "Session status unavailable."}
                status_data = await self._read_status(session.target_session_id, None)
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
                summary = None
                progress: dict[str, Any] = {}
                if (
                    receipt.status in {"dispatching", "accepted", "completed"}
                    and self._read_status is not None
                ):
                    response_status = await self._read_status(session.target_session_id, receipt)
                    summary = response_status.get("latest_summary")
                    for key in (
                        "status",
                        "pending_approvals",
                        "recent_activity",
                        "steps_since_dispatch",
                    ):
                        if key in response_status:
                            progress[key] = response_status[key]
            except VoiceProviderError as exc:
                return {"ok": False, "error": exc.code, "message": exc.safe_message}
            except (OmnigentError, SQLAlchemyError):
                return {
                    "ok": False,
                    "error": "status_unavailable",
                    "message": "Could not read turn status.",
                }
            turn_status = receipt.turn_status
            if (
                turn_status == "unknown"
                and receipt.session_item_id
                and pending_inputs.delivery_attributes_for(
                    session.target_session_id, receipt.session_item_id
                )
            ):
                turn_status = "queued"
            result: dict[str, Any] = {
                "ok": True,
                "receipt": receipt.to_tool_dict(),
                "turn_status": turn_status,
                "latest_summary": summary,
            }
            if receipt.status in {"dispatching", "accepted", "completed"}:
                result["elapsed_s"] = max(0, int(time.time() - receipt.created_at))
                if "status" in progress:
                    result["session_status"] = progress["status"]
                if "pending_approvals" in progress:
                    result["pending_approvals"] = progress["pending_approvals"]
                if "recent_activity" in progress:
                    result["recent_activity"] = progress["recent_activity"]
                if "steps_since_dispatch" in progress:
                    result["steps_since_dispatch"] = progress["steps_since_dispatch"]
            return result

        # tool_name == "submit_user_turn"
        instruction = arguments.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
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
        if shell_command_from_input(instruction) is not None:
            return {
                "ok": False,
                "error": "policy_denied",
                "message": "Direct shell input is unavailable through voice.",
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

        idem_key = arguments.get("idempotency_key", vendor_call_id or uuid.uuid4().hex)
        if not isinstance(idem_key, str) or not idem_key.strip() or len(idem_key) > 128:
            return {"ok": False, "error": "invalid_input", "message": "Invalid idempotency key."}

        async with session.lock:
            existing_id = session.receipt_by_idem.get(idem_key)
            if existing_id is not None and existing_id in session.receipts:
                existing = session.receipts[existing_id]
                if existing.instruction != instruction:
                    return {"ok": False, "error": "idempotency_conflict"}
                return {
                    "ok": True,
                    "duplicate": True,
                    "receipt": existing.to_tool_dict(),
                }

            if len(session.receipts) >= MAX_RECEIPTS_PER_SESSION:
                return {
                    "ok": False,
                    "error": "capacity_reached",
                    "message": "Start a new voice session to submit more turns.",
                }
            now = time.time()
            receipt = VoiceDelegationReceipt(
                receipt_id=derive_voice_stable_id(
                    voice_session_id=session.voice_session_id,
                    actor_user_id=session.actor_user_id,
                    target_session_id=session.target_session_id,
                    idempotency_key=idem_key,
                ),
                idempotency_key=idem_key,
                voice_session_id=session.voice_session_id,
                target_session_id=session.target_session_id,
                actor_user_id=session.actor_user_id,
                action="submit_user_turn",
                status="pending_confirmation",
                instruction=instruction,
                message_preview=sanitize_text_for_speech(instruction)[:240],
                created_at=now,
                updated_at=now,
                vendor_call_id=vendor_call_id,
            )
            session.receipts[receipt.receipt_id] = receipt
            session.receipt_by_idem[idem_key] = receipt.receipt_id
            session.publish_event(
                "delegation_confirmation_required", {"receipt": receipt.to_dict()}
            )
            return {
                "ok": True,
                "status": "pending_confirmation",
                "receipt": receipt.to_tool_dict(),
            }

    async def _observe_turns(
        self, session: VoiceLiveSession, events: AsyncGenerator[dict[str, Any], None]
    ) -> None:
        try:
            async with asyncio.timeout(session.expires_at - time.monotonic()):
                async for event in events:
                    kind = event.get("type")
                    input_stable_id = event.get("input_stable_id")
                    if input_stable_id is None or kind not in {
                        "response.in_progress",
                        "response.completed",
                        "response.incomplete",
                        "response.failed",
                        "response.cancelled",
                    }:
                        continue
                    receipt = session.receipts.get(input_stable_id)
                    if not receipt or receipt.status not in {"dispatching", "accepted"}:
                        continue
                    response = event.get("response")
                    if not isinstance(response, dict) or not isinstance(response.get("id"), str):
                        continue
                    receipt.response_id = response["id"]
                    receipt.turn_status = kind.split(".", 1)[1]
                    if kind == "response.completed":
                        receipt.status = "completed"
                        receipt.summary = "Coding turn completed."
                    receipt.updated_at = time.time()
                    session.publish_event(
                        "delegation_receipt_updated", {"receipt": receipt.to_dict()}
                    )
        except (TimeoutError, session_stream.SubscriberOverflowError):
            pass
        finally:
            await events.aclose()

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
        if self._policy_check is not None:
            try:
                await self._policy_check(actor_user_id, session)
            except VoiceProviderError:
                raise
            except Exception as exc:
                raise VoiceProviderError(
                    "policy_denied", "Cloud voice policy no longer allows this session."
                ) from exc
        async with session.lock:
            receipt = session.receipts.get(receipt_id)
            if receipt is None:
                raise VoiceProviderError("not_found", "Delegation receipt not found.")
            if receipt.status in {"accepted", "completed", "dispatching"}:
                return {"ok": True, "duplicate": True, "receipt": receipt.to_dict()}
            if receipt.status != "pending_confirmation":
                raise VoiceProviderError(
                    "invalid_state",
                    f"Receipt cannot be confirmed from status {receipt.status!r}.",
                )
            if session.turn_observer is None or session.turn_observer.done():
                events = session_stream.subscribe(
                    session.target_session_id, ready_event={"type": "ready"}
                )
                await anext(events)
                session.turn_observer = asyncio.create_task(self._observe_turns(session, events))
            receipt.status = "dispatching"
            receipt.updated_at = time.time()

        result = await self._dispatch_receipt(session, receipt, auth_headers or {})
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
        auth_headers: Mapping[str, str],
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
                receipt.receipt_id,
                auth_headers,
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

        if receipt.status == "dispatching":
            receipt.status = "accepted"
            receipt.summary = "Dispatched to the coding session."
        item_id = ack.get("item_id") or ack.get("pending_id")
        receipt.session_item_id = item_id if isinstance(item_id, str) else None
        receipt.updated_at = time.time()
        session.publish_event("delegation_receipt_updated", {"receipt": receipt.to_dict()})
        return {
            "ok": True,
            "status": receipt.status,
            "receipt": receipt.to_dict(),
            "message": "Dispatched to the coding agent. It will work in the background.",
        }

    async def subscribe_events(
        self,
        voice_session_id: str,
        *,
        actor_user_id: str | None,
    ) -> AsyncGenerator[dict[str, Any], None]:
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
            last_seq = session.seq
            yield {"type": "snapshot", "session": session.snapshot()}
            while True:
                remaining = session.expires_at - time.monotonic()
                if remaining <= 0:
                    return
                wait_s = min(remaining, LIVE_REVALIDATE_INTERVAL_S)
                try:
                    async with asyncio.timeout(wait_s):
                        item = await queue.get()
                except TimeoutError:
                    if session.expired or session.state == "closed":
                        return
                    try:
                        if self._auth_check is not None:
                            await self._auth_check(
                                actor_user_id, session.target_session_id, "read"
                            )
                        if self._policy_check is not None:
                            await self._policy_check(actor_user_id, session)
                    except Exception:  # noqa: BLE001 - close stream when access/policy revoked
                        return
                    continue
                if item is None or session.expired:
                    return
                seq = item["seq"]
                if seq <= last_seq:
                    continue
                if seq != last_seq + 1:
                    last_seq = session.seq
                    yield {"type": "snapshot", "session": session.snapshot()}
                else:
                    last_seq = seq
                    yield item
        finally:
            session.event_queues.discard(queue)
            if not session.event_queues and session.state in {"active", "negotiating"}:
                session.state = "disconnected"
                task = session.sideband_task
                ws = session.sideband_ws
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                if ws is not None and session.sideband_ws is ws:
                    session.sideband_ws = None
                    await ws.close()
                for task in session.tool_tasks:
                    task.cancel()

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


def _extract_reasoning_text(item: Any) -> str:
    data = getattr(item, "data", None)
    summary = getattr(data, "summary", None)
    if isinstance(summary, list):
        parts: list[str] = []
        for entry in summary:
            text = getattr(entry, "text", None)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
            elif isinstance(entry, Mapping) and isinstance(entry.get("text"), str):
                parts.append(str(entry["text"]).strip())
        if parts:
            return " ".join(parts)
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    return _extract_item_text(item)


def _summarize_activity_item(item: Any) -> str | None:
    """Build a bounded, speech-safe progress breadcrumb without leaking raw tool args/outputs."""
    kind = str(getattr(item, "type", "") or "")
    data = getattr(item, "data", None)
    if kind == "function_call":
        raw_name = getattr(data, "name", None)
        if isinstance(raw_name, str) and raw_name.strip():
            safe_name = re.sub(r"[^A-Za-z0-9_.:-]+", " ", raw_name).strip()[:64]
            if safe_name:
                return f"Tool: {safe_name}"
        return "Tool call"
    if kind == "reasoning":
        text = sanitize_text_for_speech(_extract_reasoning_text(item))
        if text:
            return f"Thinking: {text[:140]}"
        return None
    if (
        kind == "message"
        and getattr(data, "role", None) == "assistant"
        and not getattr(data, "is_meta", False)
        and not getattr(data, "interrupted", False)
    ):
        text = sanitize_text_for_speech(_extract_item_text(item))
        if text:
            return f"Note: {text[:160]}"
    return None


def _build_recent_activity(items: list[Any]) -> list[str]:
    """Collapse consecutive identical tool names into compact speech-safe breadcrumbs."""
    breadcrumbs: list[str] = []
    last_label: str | None = None
    repeat_count = 0
    for item in items:
        label = _summarize_activity_item(item)
        if not label:
            continue
        if label == last_label and label.startswith("Tool: "):
            repeat_count += 1
            breadcrumbs[-1] = f"{label} (×{repeat_count})"
        else:
            last_label = label
            repeat_count = 1
            breadcrumbs.append(label)
    return breadcrumbs[-MAX_RECENT_ACTIVITY_ITEMS:]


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

    async def _read_status(
        target_session_id: str, receipt: VoiceDelegationReceipt | None
    ) -> dict[str, Any]:
        conv = await asyncio.to_thread(conversation_store.get_conversation, target_session_id)
        if conv is None:
            raise VoiceProviderError("not_found", "Target session not found.")
        activity_map = await asyncio.to_thread(
            conversation_store.get_session_activity, [target_session_id]
        )
        activity = activity_map.get(target_session_id)
        anchor = None
        if receipt and receipt.session_item_id:
            anchor = await asyncio.to_thread(
                conversation_store.get_item, target_session_id, receipt.session_item_id
            )
        items_page = await asyncio.to_thread(
            conversation_store.list_items,
            target_session_id,
            20,
            anchor.id if anchor else None,
            None,
            "asc" if anchor else "desc",
            None,
        )
        raw_items = list(items_page.data or [])
        chronological = raw_items if anchor else list(reversed(raw_items))
        latest_summary: str | None = None
        for item in reversed(chronological):
            if (
                receipt
                and receipt.status == "completed"
                and receipt.response_id
                and getattr(item, "response_id", None) != receipt.response_id
            ):
                continue
            if (
                getattr(item, "type", "message") == "message"
                and getattr(item.data, "role", None) == "assistant"
                and not getattr(item.data, "is_meta", False)
                and not getattr(item.data, "interrupted", False)
            ):
                text = _extract_item_text(item)
                if text:
                    latest_summary = sanitize_text_for_speech(text)[:500]
                    break
        recent_activity = _build_recent_activity(chronological)
        pending_approvals = int(
            getattr(activity, "pending_elicitations_count", None)
            or getattr(conv, "pending_elicitations_count", None)
            or 0
        )
        status_label = getattr(activity, "live_status", None) or "idle"
        result: dict[str, Any] = {
            "target_session_id": target_session_id,
            "status": str(status_label),
            "pending_approvals": pending_approvals,
            "latest_summary": latest_summary,
            "recent_activity": recent_activity,
        }
        if receipt is not None:
            result["steps_since_dispatch"] = sum(
                1
                for item in chronological
                if getattr(item, "type", "") in {"function_call", "message"}
            )
        return result

    async def _dispatch_turn(
        _actor_user_id: str | None,
        target_session_id: str,
        instruction: str,
        stable_id: str,
        auth_headers: Mapping[str, str],
    ) -> dict[str, Any]:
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
