"""Provider-neutral Read-Aloud / Text-to-Speech (TTS) adapters.

Provider interfaces from ``designs/provider-neutral-voice.md``:

- Independent synthesis seam (never dispatches a model turn or mutates agent
  session state).
- OpenAI Audio Speech streaming TTS (``POST /v1/audio/speech``) and ElevenLabs
  streaming TTS (``POST /v1/text-to-speech/{voice_id}/stream``) with server-held
  credentials, verified TLS, bounded chunk streaming, voice/model allowlist
  validation, and sanitized error classification.
- Deterministic fake synthesis adapter for hermetic contract tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import struct
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import anyio
import httpx

from omnigent.server.voice import (
    DEFAULT_TTS_SPEED,
    MAX_TTS_INPUT_CHARS,
    MAX_TTS_SPEECH_CHARS,
    MAX_TTS_SPEED,
    MIN_TTS_SPEED,
    PROVIDER_ELEVENLABS,
    PROVIDER_FAKE,
    PROVIDER_OPENAI,
    TRUNCATION_NOTICE,
    CloudProviderConfig,
    build_tls_ssl_context,
    load_voice_config,
    sanitize_text_for_speech,
)
from omnigent.server.voice_stt import VoiceProviderError, classify_provider_error

_TTS_CHUNK_BYTES = 16_384
_MAX_TTS_RESPONSE_BYTES = 20 * 1024 * 1024  # 20 MiB safety ceiling per read-aloud clip
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

HttpClientFactory = Callable[[httpx.Timeout, Any], httpx.AsyncClient]


def _default_http_client(timeout: httpx.Timeout, verify: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, verify=verify, follow_redirects=False)


@dataclass(frozen=True)
class SynthesisRequest:
    """Validated synthesis parameters for one read-aloud request."""

    text: str
    model: str | None = None
    voice: str | None = None
    speed: float = DEFAULT_TTS_SPEED


@dataclass
class SynthesisStream:
    """Streaming audio response returned by a synthesis provider."""

    provider_id: str
    content_type: str
    sanitized_text: str
    chunks: AsyncIterator[bytes]
    truncated: bool = False
    close_fn: Callable[[], Any] | None = None

    async def aclose(self) -> None:
        if self.close_fn is not None:
            result = self.close_fn()
            if hasattr(result, "__await__"):
                await result


@runtime_checkable
class SynthesisProvider(Protocol):
    """Protocol implemented by server-side TTS providers."""

    provider_id: str

    async def synthesize(self, request: SynthesisRequest) -> SynthesisStream:
        """Start streaming synthesized audio for *request*."""
        ...


def prepare_speech_text(text: str) -> tuple[str, bool]:
    """Validate bounds and transform *text* into speech-safe prose."""
    if not isinstance(text, str) or not text.strip():
        raise VoiceProviderError("empty_text", "Nothing to read aloud.")
    if len(text) > MAX_TTS_INPUT_CHARS:
        raise VoiceProviderError("invalid_text", "Read-aloud input exceeds the length limit.")
    sanitized = sanitize_text_for_speech(text)
    if not sanitized:
        raise VoiceProviderError("empty_text", "Nothing speakable after sanitizing text.")
    if len(sanitized) > MAX_TTS_SPEECH_CHARS:
        return sanitized[
            : MAX_TTS_SPEECH_CHARS - len(TRUNCATION_NOTICE)
        ].rstrip() + TRUNCATION_NOTICE, True
    return sanitized, False


def _validate_speed(speed: float) -> float:
    return round(max(MIN_TTS_SPEED, min(MAX_TTS_SPEED, float(speed))), 2)


class OpenAITTSEngine:
    """Streaming TTS adapter backed by OpenAI ``POST /v1/audio/speech``."""

    provider_id = PROVIDER_OPENAI

    def __init__(
        self,
        config: CloudProviderConfig,
        *,
        http_client_factory: HttpClientFactory | None = None,
    ) -> None:
        self._config = config
        self._http_client_factory = http_client_factory or _default_http_client

    async def synthesize(self, request: SynthesisRequest) -> SynthesisStream:
        api_key = await asyncio.to_thread(self._config.resolve_api_key)
        if not api_key:
            raise VoiceProviderError(
                "auth_failed", "OpenAI API key is not configured on the server."
            )

        sanitized, truncated = prepare_speech_text(request.text)
        model = (request.model or "").strip() or self._config.default_tts_model
        if model not in self._config.tts_models:
            raise VoiceProviderError(
                "model_unavailable",
                f"Model {model!r} is not enabled for OpenAI text-to-speech.",
            )
        allowed_voices = {v.id for v in self._config.voices}
        voice = (request.voice or "").strip() or self._config.default_voice
        if not _VOICE_ID_RE.match(voice) or (allowed_voices and voice not in allowed_voices):
            raise VoiceProviderError(
                "invalid_voice", f"Voice {voice!r} is not enabled for OpenAI text-to-speech."
            )
        speed = _validate_speed(request.speed)

        url = f"{self._config.base_url.rstrip('/')}/v1/audio/speech"
        verify = build_tls_ssl_context(url) or False
        timeout = httpx.Timeout(connect=self._config.timeout_s, read=45.0, write=15.0, pool=10.0)
        client = self._http_client_factory(timeout, verify)
        payload = {
            "model": model,
            "voice": voice,
            "input": sanitized,
            "response_format": "mp3",
            "speed": speed,
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
            "Accept-Encoding": "identity",
        }
        return await _open_streaming_http_tts(
            client=client,
            provider_id=PROVIDER_OPENAI,
            url=url,
            headers=headers,
            payload=payload,
            sanitized_text=sanitized,
            truncated=truncated,
            default_content_type="audio/mpeg",
        )


class ElevenLabsTTSEngine:
    """Streaming TTS adapter backed by ElevenLabs ``POST /v1/text-to-speech/{voice_id}/stream``."""

    provider_id = PROVIDER_ELEVENLABS

    def __init__(
        self,
        config: CloudProviderConfig,
        *,
        http_client_factory: HttpClientFactory | None = None,
    ) -> None:
        self._config = config
        self._http_client_factory = http_client_factory or _default_http_client

    async def synthesize(self, request: SynthesisRequest) -> SynthesisStream:
        api_key = await asyncio.to_thread(self._config.resolve_api_key)
        if not api_key:
            raise VoiceProviderError(
                "auth_failed", "ElevenLabs API key is not configured on the server."
            )

        sanitized, truncated = prepare_speech_text(request.text)
        model = (request.model or "").strip() or self._config.default_tts_model
        if model not in self._config.tts_models:
            raise VoiceProviderError(
                "model_unavailable",
                f"Model {model!r} is not enabled for ElevenLabs text-to-speech.",
            )
        allowed_voices = {v.id for v in self._config.voices}
        voice = (request.voice or "").strip() or self._config.default_voice
        if not _VOICE_ID_RE.match(voice) or (allowed_voices and voice not in allowed_voices):
            raise VoiceProviderError(
                "invalid_voice",
                f"Voice {voice!r} is not enabled for ElevenLabs text-to-speech.",
            )
        # ElevenLabs speed range is narrower (0.7 - 1.2); clamp safely inside provider bounds.
        speed = round(max(0.7, min(1.2, _validate_speed(request.speed))), 2)

        url = f"{self._config.base_url.rstrip('/')}/v1/text-to-speech/{voice}/stream"
        verify = build_tls_ssl_context(url) or False
        timeout = httpx.Timeout(connect=self._config.timeout_s, read=45.0, write=15.0, pool=10.0)
        client = self._http_client_factory(timeout, verify)
        payload = {
            "text": sanitized,
            "model_id": model,
            "voice_settings": {
                "stability": 0.45,
                "similarity_boost": 0.75,
                "speed": speed,
            },
        }
        headers = {
            "xi-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
            "Accept-Encoding": "identity",
        }
        return await _open_streaming_http_tts(
            client=client,
            provider_id=PROVIDER_ELEVENLABS,
            url=url,
            headers=headers,
            payload=payload,
            sanitized_text=sanitized,
            truncated=truncated,
            default_content_type="audio/mpeg",
        )


async def _open_streaming_http_tts(
    *,
    client: httpx.AsyncClient,
    provider_id: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    sanitized_text: str,
    truncated: bool,
    default_content_type: str,
) -> SynthesisStream:
    """Open a streaming HTTP POST request and wrap it in a bounded :class:`SynthesisStream`."""
    req = client.build_request("POST", url, headers=headers, json=payload)
    try:
        response = await client.send(req, stream=True)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await client.aclose()
        raise
    except httpx.TimeoutException as exc:
        await client.aclose()
        raise VoiceProviderError(
            "timeout", f"Timed out contacting {provider_id} speech service."
        ) from exc
    except Exception as exc:
        await client.aclose()
        raise VoiceProviderError(
            "connection_failed", f"Could not reach {provider_id} speech service."
        ) from exc

    if response.status_code >= 400:
        status_code = response.status_code
        vendor_code: str | None = None
        vendor_type: str | None = None
        try:
            error_limit = 8192
            if response.is_stream_consumed:
                prefix = response.content[:error_limit]
            else:
                prefix = bytearray()
                async for chunk in response.aiter_raw():
                    prefix.extend(chunk[: error_limit - len(prefix)])
                    if len(prefix) == error_limit:
                        break
            with contextlib.suppress(ValueError):
                parsed = json.loads(prefix)
                if isinstance(parsed, dict):
                    err = parsed.get("error") or parsed.get("detail")
                    if isinstance(err, dict):
                        vendor_code = str(err.get("code") or err.get("status") or "")
                        vendor_type = str(err.get("type") or "")
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await response.aclose()
                finally:
                    await client.aclose()
        code, message = classify_provider_error(
            provider=provider_id,
            status_code=status_code,
            vendor_code=vendor_code,
            vendor_type=vendor_type,
        )
        raise VoiceProviderError(code, message)

    content_type = (
        response.headers.get("content-type", default_content_type).split(";", 1)[0].strip()
    )
    if not content_type.startswith("audio/"):
        content_type = default_content_type

    closed = False

    async def _close() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        with contextlib.suppress(Exception):
            await response.aclose()
        with contextlib.suppress(Exception):
            await client.aclose()

    async def _iter_chunks() -> AsyncIterator[bytes]:
        total = 0
        try:
            async for chunk in response.aiter_bytes(chunk_size=_TTS_CHUNK_BYTES):
                if not chunk:
                    continue
                total += len(chunk)
                if total > _MAX_TTS_RESPONSE_BYTES:
                    break
                yield chunk
        finally:
            with anyio.CancelScope(shield=True):
                await _close()

    return SynthesisStream(
        provider_id=provider_id,
        content_type=content_type,
        sanitized_text=sanitized_text,
        truncated=truncated,
        chunks=_iter_chunks(),
        close_fn=_close,
    )


def _minimal_silent_wav(duration_ms: int = 120, sample_rate: int = 16_000) -> bytes:
    """Build a valid tiny silent PCM WAV clip for deterministic TTS tests."""
    num_samples = max(1, sample_rate * duration_ms // 1000)
    data = b"\x00\x00" * num_samples
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data),
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        1,  # mono
        sample_rate,
        sample_rate * 2,
        2,
        16,
        b"data",
        len(data),
    )
    return header + data


class FakeTTSEngine:
    """Deterministic synthesis provider for contract and route tests."""

    provider_id = PROVIDER_FAKE

    def __init__(self) -> None:
        self.last_sanitized_text: str | None = None
        self.last_request: SynthesisRequest | None = None

    async def synthesize(self, request: SynthesisRequest) -> SynthesisStream:
        sanitized, truncated = prepare_speech_text(request.text)
        self.last_sanitized_text = sanitized
        self.last_request = request
        wav = _minimal_silent_wav()

        async def _chunks() -> AsyncIterator[bytes]:
            mid = len(wav) // 2
            yield wav[:mid]
            yield wav[mid:]

        return SynthesisStream(
            provider_id=PROVIDER_FAKE,
            content_type="audio/wav",
            sanitized_text=sanitized,
            truncated=truncated,
            chunks=_chunks(),
        )


def resolve_tts_provider(
    provider: str,
    *,
    server_config: Mapping[str, Any] | None = None,
    http_client_factory: HttpClientFactory | None = None,
) -> SynthesisProvider:
    """Resolve an authorized server-side synthesis provider (fail closed)."""
    cfg = load_voice_config(server_config)
    if not cfg.enabled:
        raise VoiceProviderError("voice_disabled", "Voice synthesis is disabled on this server.")
    normalized = provider.strip().lower()
    if normalized == PROVIDER_OPENAI:
        assert cfg.openai is not None
        reason = cfg.openai.disabled_reason(voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud)
        if reason:
            raise VoiceProviderError(
                reason or "unavailable", f"OpenAI speech unavailable: {reason}"
            )
        return OpenAITTSEngine(cfg.openai, http_client_factory=http_client_factory)
    if normalized == PROVIDER_ELEVENLABS:
        assert cfg.elevenlabs is not None
        reason = cfg.elevenlabs.disabled_reason(
            voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud
        )
        if reason:
            raise VoiceProviderError(
                reason or "unavailable", f"ElevenLabs speech unavailable: {reason}"
            )
        return ElevenLabsTTSEngine(cfg.elevenlabs, http_client_factory=http_client_factory)
    raise VoiceProviderError(
        "unsupported_provider", f"Unsupported server TTS provider: {provider!r}"
    )
