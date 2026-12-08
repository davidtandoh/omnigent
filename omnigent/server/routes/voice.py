"""Voice capabilities, streaming Read-Aloud (TTS), and user voice settings routes.

Routes mounted under ``/v1``:

- ``GET /v1/voice/capabilities`` — sanitized provider/profile descriptors (no secrets).
- ``POST /v1/voice/tts`` — streaming read-aloud synthesis for completed assistant
  text; never dispatches a model turn or mutates session state.
- ``GET /v1/settings/voice`` / ``PUT /v1/settings/voice`` — per-user non-secret
  voice preferences (profile, STT/TTS provider, model, voice, language, keyterms,
  speed, sanitization mode, and explicit cloud opt-in).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette import status

from omnigent.debug_logging import debug_event
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider, effective_admin, local_single_user_enabled
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.voice import (
    DEFAULT_SANITIZE_MODE,
    DEFAULT_TTS_SPEED,
    MAX_KEYTERMS,
    MAX_TTS_INPUT_CHARS,
    MAX_TTS_SPEED,
    MIN_TTS_SPEED,
    PROVIDER_BROWSER,
    VOICE_SECRET_NAMES,
    default_voice_settings,
    delete_voice_credential,
    load_voice_config,
    normalize_voice_settings,
    store_voice_credential,
    voice_capabilities,
)
from omnigent.server.voice_live import MAX_SDP_CHARS, VoiceLiveManager, extract_auth_headers
from omnigent.server.voice_stt import VoiceProviderError
from omnigent.server.voice_tts import (
    SynthesisProvider,
    SynthesisRequest,
    resolve_tts_provider,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.user_settings_store import UserSettingsStore

_logger = logging.getLogger(__name__)

MAX_TTS_CONCURRENT_ENV = "OMNIGENT_VOICE_MAX_TTS_STREAMS"
DEFAULT_MAX_TTS_STREAMS = 4


def _max_tts_streams() -> int:
    raw = os.environ.get(MAX_TTS_CONCURRENT_ENV, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_TTS_STREAMS
    return value if value > 0 else DEFAULT_MAX_TTS_STREAMS


class VoiceTTSRequestBody(BaseModel):
    """Request payload for ``POST /v1/voice/tts``."""

    text: str = Field(min_length=1, max_length=MAX_TTS_INPUT_CHARS)
    profile: str | None = Field(default=None, max_length=128)
    provider: str | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=128)
    voice: str | None = Field(default=None, max_length=64)
    speed: float = Field(default=DEFAULT_TTS_SPEED, ge=MIN_TTS_SPEED, le=MAX_TTS_SPEED)
    sanitize_mode: str = Field(default=DEFAULT_SANITIZE_MODE, max_length=32)


class VoiceSettingsPayload(BaseModel):
    """Per-user non-secret voice preferences."""

    profile: str = Field(default="local", max_length=128)
    stt_provider: str = Field(default="auto", max_length=64)
    stt_model: str | None = Field(default=None, max_length=128)
    stt_language: str | None = Field(default=None, max_length=24)
    stt_keyterms: list[str] = Field(default_factory=list, max_length=MAX_KEYTERMS)
    tts_provider: str = Field(default="browser", max_length=64)
    tts_model: str | None = Field(default=None, max_length=128)
    tts_voice: str | None = Field(default=None, max_length=64)
    tts_speed: float = Field(default=DEFAULT_TTS_SPEED, ge=MIN_TTS_SPEED, le=MAX_TTS_SPEED)
    tts_sanitize_mode: str = Field(default=DEFAULT_SANITIZE_MODE, max_length=32)
    conversation_mode: str = Field(default="cascaded", max_length=32)
    conversation_provider: str = Field(default="cascaded", max_length=64)
    conversation_model: str | None = Field(default=None, max_length=128)
    conversation_voice: str | None = Field(default=None, max_length=64)
    conversation_turn_mode: str = Field(default="manual", max_length=32)
    conversation_confirm_dispatch: bool = True
    cloud_opt_in: bool = False


class CreateVoiceSessionPayload(BaseModel):
    """Request payload for ``POST /v1/voice/sessions``."""

    model_config = ConfigDict(extra="forbid")

    target_session_id: str = Field(min_length=1, max_length=128)
    model: str | None = Field(default=None, max_length=128)
    voice: str | None = Field(default=None, max_length=64)
    confirm_dispatch: bool = True


class NegotiateVoiceSessionPayload(BaseModel):
    """WebRTC SDP offer payload for ``POST /v1/voice/sessions/{id}/negotiate``."""

    model_config = ConfigDict(extra="forbid")

    sdp: str = Field(min_length=1, max_length=MAX_SDP_CHARS)


def _http_status_for_voice_error(code: str) -> int:
    if code in {
        "empty_text",
        "invalid_voice",
        "unsupported_provider",
        "unknown_profile",
        "invalid_sdp",
        "invalid_state",
    }:
        return 400
    if code == "not_found":
        return 404
    if code in {"auth_failed", "api_key_missing"}:
        return 503
    if code in {"voice_disabled", "cloud_disabled", "provider_disabled", "forbidden"}:
        return 403
    if code in {"rate_limited", "capacity_reached"}:
        return 429
    if code == "model_unavailable":
        return 400
    if code in {"timeout", "upstream_unavailable", "connection_failed"}:
        return 502
    return 502


class VoiceCredentialPayload(BaseModel):
    """Write-only API key update payload for a cloud voice provider."""

    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(min_length=8, max_length=512)


async def _can_manage_voice_credentials(
    user_id: str | None,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> bool:
    """Return True when the caller may manage server-wide voice provider credentials."""
    if auth_provider is None or permission_store is None or local_single_user_enabled():
        return True
    if user_id is None:
        return False
    is_admin = await asyncio.to_thread(permission_store.is_admin, user_id)
    return effective_admin(is_admin)


def create_voice_router(
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    server_config: Mapping[str, Any] | None = None,
    user_settings_store: UserSettingsStore | None = None,
    tts_provider_resolver: Callable[[str], SynthesisProvider] | None = None,
    live_manager: VoiceLiveManager | None = None,
) -> APIRouter:
    """Build the router for voice capabilities, TTS, live sessions, and settings."""
    router = APIRouter()
    tts_slots = asyncio.Semaphore(_max_tts_streams())
    manager = live_manager or VoiceLiveManager(server_config=server_config)

    @router.get("/voice/capabilities")
    async def get_voice_capabilities(request: Request) -> dict[str, Any]:
        """Return sanitized voice capabilities and server-authorized profiles."""
        user_id = require_user(request, auth_provider)
        can_manage = await _can_manage_voice_credentials(user_id, auth_provider, permission_store)
        return await asyncio.to_thread(
            voice_capabilities, server_config, can_manage_credentials=can_manage
        )

    @router.put("/voice/providers/{provider}/credential")
    async def save_provider_credential(
        request: Request,
        provider: str,
        body: VoiceCredentialPayload,
    ) -> dict[str, Any]:
        """Store a cloud voice provider API key write-only on the server."""
        user_id = require_user(request, auth_provider)
        can_manage = await _can_manage_voice_credentials(user_id, auth_provider, permission_store)
        if not can_manage:
            raise OmnigentError(
                "Only workspace administrators can configure server voice credentials",
                code=ErrorCode.FORBIDDEN,
            )
        normalized_provider = provider.strip().lower()
        if normalized_provider not in VOICE_SECRET_NAMES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported voice credential provider: {provider!r}",
            )
        cfg = load_voice_config(server_config)
        if not cfg.enabled or not cfg.allow_cloud:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Cloud voice credentials cannot be configured while cloud voice is disabled."
                ),
            )
        try:
            await asyncio.to_thread(store_voice_credential, normalized_provider, body.api_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _logger.info(
            "voice provider credential updated: provider=%s",
            normalized_provider,
            extra=debug_event("voice_credential", phase="saved", provider=normalized_provider),
        )
        return await asyncio.to_thread(
            voice_capabilities, server_config, can_manage_credentials=True
        )

    @router.delete("/voice/providers/{provider}/credential")
    async def remove_provider_credential(
        request: Request,
        provider: str,
    ) -> dict[str, Any]:
        """Delete a stored cloud voice provider API key from the server secret store."""
        user_id = require_user(request, auth_provider)
        can_manage = await _can_manage_voice_credentials(user_id, auth_provider, permission_store)
        if not can_manage:
            raise OmnigentError(
                "Only workspace administrators can remove server voice credentials",
                code=ErrorCode.FORBIDDEN,
            )
        normalized_provider = provider.strip().lower()
        if normalized_provider not in VOICE_SECRET_NAMES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported voice credential provider: {provider!r}",
            )
        await asyncio.to_thread(delete_voice_credential, normalized_provider)
        _logger.info(
            "voice provider credential removed: provider=%s",
            normalized_provider,
            extra=debug_event("voice_credential", phase="removed", provider=normalized_provider),
        )
        return await asyncio.to_thread(
            voice_capabilities, server_config, can_manage_credentials=True
        )

    @router.get("/settings/voice")
    async def get_voice_settings(request: Request) -> dict[str, Any]:
        """Read the caller's saved non-secret voice preferences."""
        user_id = require_user(request, auth_provider)
        if user_settings_store is None:
            return default_voice_settings()
        return await asyncio.to_thread(user_settings_store.get_voice_settings, user_id=user_id)

    @router.put("/settings/voice")
    async def save_voice_settings(request: Request, body: VoiceSettingsPayload) -> dict[str, Any]:
        """Save the caller's non-secret voice preferences."""
        user_id = require_user(request, auth_provider)
        payload = body.model_dump()
        if user_settings_store is None:
            return normalize_voice_settings(payload)
        try:
            return await asyncio.to_thread(
                user_settings_store.save_voice_settings, payload, user_id=user_id
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/voice/tts")
    async def synthesize_speech(request: Request, body: VoiceTTSRequestBody) -> StreamingResponse:
        """Stream synthesized audio for read-aloud without creating an agent turn."""
        require_user(request, auth_provider)
        cfg = load_voice_config(server_config)
        if not cfg.enabled:
            raise HTTPException(
                status_code=403, detail="Voice synthesis is disabled on this server."
            )

        role_spec = None
        if body.profile:
            profile = cfg.profiles.get(body.profile.strip())
            if profile is None:
                raise HTTPException(
                    status_code=400, detail=f"Unknown voice profile: {body.profile!r}"
                )
            role_spec = profile.synthesis

        provider_id = (body.provider or "").strip().lower() or (
            role_spec.provider if role_spec else ""
        )
        if not provider_id or provider_id == PROVIDER_BROWSER:
            raise HTTPException(
                status_code=400,
                detail="Browser speech synthesis runs client-side; specify a server TTS provider.",
            )

        model = (body.model or "").strip() or (role_spec.model if role_spec else None)
        voice = (body.voice or "").strip() or (role_spec.voice if role_spec else None)
        speed = (
            body.speed
            if body.speed is not None
            else (
                role_spec.speed if role_spec and role_spec.speed is not None else DEFAULT_TTS_SPEED
            )
        )

        if tts_slots.locked():
            raise HTTPException(
                status_code=429,
                detail="Too many concurrent read-aloud requests; try again shortly.",
            )

        await tts_slots.acquire()
        started = time.monotonic()
        try:
            if tts_provider_resolver is not None:
                provider = tts_provider_resolver(provider_id)
            else:
                provider = resolve_tts_provider(provider_id, server_config=server_config)
            stream = await provider.synthesize(
                SynthesisRequest(
                    text=body.text,
                    model=model,
                    voice=voice,
                    speed=speed,
                    sanitize_mode=body.sanitize_mode,
                )
            )
        except VoiceProviderError as exc:
            tts_slots.release()
            _logger.warning(
                "voice tts rejected: provider=%s code=%s",
                provider_id,
                exc.code,
                extra=debug_event(
                    "voice_tts", phase="error", provider=provider_id, error_code=exc.code
                ),
            )
            raise HTTPException(
                status_code=_http_status_for_voice_error(exc.code),
                detail=exc.safe_message,
            ) from exc
        except Exception:
            tts_slots.release()
            _logger.exception(
                "voice tts failed unexpectedly: provider=%s",
                provider_id,
                extra=debug_event("voice_tts", phase="error", provider=provider_id),
            )
            raise HTTPException(status_code=502, detail="Voice synthesis failed.") from None

        async def _guarded_chunks() -> AsyncIterator[bytes]:
            first_byte_s: float | None = None
            total_bytes = 0
            try:
                async for chunk in stream.chunks:
                    if first_byte_s is None:
                        first_byte_s = round(time.monotonic() - started, 3)
                    total_bytes += len(chunk)
                    yield chunk
            finally:
                await stream.aclose()
                tts_slots.release()
                _logger.info(
                    "voice tts complete: provider=%s first_byte_s=%s bytes=%d total_s=%.3f",
                    stream.provider_id,
                    first_byte_s,
                    total_bytes,
                    time.monotonic() - started,
                    extra=debug_event(
                        "voice_tts",
                        phase="complete",
                        provider=stream.provider_id,
                        first_byte_s=first_byte_s,
                        bytes=total_bytes,
                    ),
                )

        return StreamingResponse(
            _guarded_chunks(),
            media_type=stream.content_type,
            headers={
                "Cache-Control": "no-store",
                "X-Voice-Provider": stream.provider_id,
            },
        )

    @router.post("/voice/sessions", status_code=201)
    async def create_voice_session(
        request: Request, body: CreateVoiceSessionPayload
    ) -> dict[str, Any]:
        """Create an authorized, session-bound GPT-Live conversation session."""
        user_id = require_user(request, auth_provider)
        try:
            session = await manager.create_session(
                actor_user_id=user_id,
                target_session_id=body.target_session_id.strip(),
                model=body.model,
                voice=body.voice,
                confirm_dispatch=body.confirm_dispatch,
                auth_headers=extract_auth_headers(request.headers),
            )
            return session.snapshot()
        except VoiceProviderError as exc:
            raise HTTPException(
                status_code=_http_status_for_voice_error(exc.code), detail=exc.safe_message
            ) from exc

    @router.get("/voice/sessions/{voice_session_id}")
    async def get_voice_session(request: Request, voice_session_id: str) -> dict[str, Any]:
        """Return bounded live session context and outstanding receipts (rechecks auth)."""
        user_id = require_user(request, auth_provider)
        try:
            session = await manager.get_session(
                voice_session_id, actor_user_id=user_id, require_level="read"
            )
            return session.snapshot()
        except VoiceProviderError as exc:
            raise HTTPException(
                status_code=_http_status_for_voice_error(exc.code), detail=exc.safe_message
            ) from exc

    @router.post("/voice/sessions/{voice_session_id}/negotiate")
    async def negotiate_voice_session(
        request: Request, voice_session_id: str, body: NegotiateVoiceSessionPayload
    ) -> dict[str, Any]:
        """Relay WebRTC SDP offer to OpenAI and attach server-side sideband control."""
        user_id = require_user(request, auth_provider)
        try:
            return await manager.negotiate_webrtc(
                voice_session_id, actor_user_id=user_id, sdp_offer=body.sdp
            )
        except VoiceProviderError as exc:
            raise HTTPException(
                status_code=_http_status_for_voice_error(exc.code), detail=exc.safe_message
            ) from exc

    @router.post("/voice/sessions/{voice_session_id}/receipts/{receipt_id}/confirm")
    async def confirm_voice_receipt(
        request: Request, voice_session_id: str, receipt_id: str
    ) -> dict[str, Any]:
        """Explicitly confirm and dispatch a pending live voice delegation receipt."""
        user_id = require_user(request, auth_provider)
        try:
            return await manager.confirm_receipt(
                voice_session_id,
                receipt_id,
                actor_user_id=user_id,
                auth_headers=extract_auth_headers(request.headers),
            )
        except VoiceProviderError as exc:
            raise HTTPException(
                status_code=_http_status_for_voice_error(exc.code), detail=exc.safe_message
            ) from exc

    @router.post("/voice/sessions/{voice_session_id}/receipts/{receipt_id}/cancel")
    async def cancel_voice_receipt(
        request: Request, voice_session_id: str, receipt_id: str
    ) -> dict[str, Any]:
        """Cancel a pending live voice delegation receipt without dispatching."""
        user_id = require_user(request, auth_provider)
        try:
            return await manager.cancel_receipt(
                voice_session_id, receipt_id, actor_user_id=user_id
            )
        except VoiceProviderError as exc:
            raise HTTPException(
                status_code=_http_status_for_voice_error(exc.code), detail=exc.safe_message
            ) from exc

    @router.delete("/voice/sessions/{voice_session_id}")
    async def close_voice_session(request: Request, voice_session_id: str) -> dict[str, Any]:
        """Close the live voice session & sideband without cancelling coding agent work."""
        user_id = require_user(request, auth_provider)
        try:
            return await manager.close_session(voice_session_id, actor_user_id=user_id)
        except VoiceProviderError as exc:
            raise HTTPException(
                status_code=_http_status_for_voice_error(exc.code), detail=exc.safe_message
            ) from exc

    @router.websocket("/voice/sessions/{voice_session_id}/events")
    async def voice_session_events(websocket: WebSocket, voice_session_id: str) -> None:
        """Stream normalized live voice captions and delegation receipt events."""
        user_id: str | None = None
        if auth_provider is not None:
            user_id = auth_provider.get_user_id(websocket)
            if user_id is None:
                raise WebSocketException(
                    code=status.WS_1008_POLICY_VIOLATION,
                    reason="authentication required",
                )
        try:
            await manager.get_session(
                voice_session_id, actor_user_id=user_id, require_level="read"
            )
        except VoiceProviderError:
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="voice session unavailable",
            ) from None

        await websocket.accept()
        try:
            async for event in manager.subscribe_events(voice_session_id, actor_user_id=user_id):
                await websocket.send_text(json.dumps(event))
        except WebSocketDisconnect:
            return
        except Exception:  # noqa: BLE001
            with contextlib.suppress(RuntimeError):
                await websocket.close()

    return router
