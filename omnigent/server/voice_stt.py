"""Provider-neutral async streaming STT adapters (OpenAI Realtime + ElevenLabs Scribe).

Implements Slice 0/1 from ``designs/provider-neutral-voice.md``:

- Stateful PCM16 resampler (16 kHz client stream → 24 kHz OpenAI Realtime)
  that preserves phase and trailing samples across chunk boundaries.
- Additive :class:`AsyncDictationStreamHandle` protocol with bounded event
  queues, independent receive loops, segment deduplication, late-frame
  suppression, and sanitized error classification.
- First-class OpenAI Realtime Transcription (``gpt-live-transcribe`` /
  ``gpt-4o-transcribe``) and ElevenLabs Scribe Realtime (``scribe_v3_live`` /
  ``scribe_v2_realtime``) adapters using server-held credentials and verified
  TLS.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import logging
import time
from array import array
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlencode

from omnigent.server.dictation import SAMPLE_RATE
from omnigent.server.voice import (
    PROVIDER_ELEVENLABS,
    PROVIDER_OPENAI,
    CloudProviderConfig,
    VoiceServerConfig,
    build_tls_ssl_context,
    load_voice_config,
    normalize_keyterms,
    normalize_language,
    to_websocket_base_url,
)

_logger = logging.getLogger(__name__)

OPENAI_PCM_RATE = 24_000
ELEVENLABS_PCM_RATE = SAMPLE_RATE  # 16 kHz native

MAX_EVENT_QUEUE_SIZE = 128
MAX_DEDUP_SEGMENTS = 256
MAX_AUDIO_SECONDS = 600.0
DEFAULT_CONNECT_TIMEOUT_S = 12.0
DEFAULT_STOP_TIMEOUT_S = 8.0


class Pcm16Resampler:
    """Stateful mono signed 16-bit PCM linear resampler (no numpy required).

    Preserves fractional read position, last sample, and any odd trailing byte
    across chunk boundaries so streaming chunks resample seamlessly without
    dropping tail audio.
    """

    def __init__(self, in_rate: int = SAMPLE_RATE, out_rate: int = OPENAI_PCM_RATE) -> None:
        if in_rate <= 0 or out_rate <= 0:
            raise ValueError("sample rates must be positive")
        self._in_rate = in_rate
        self._out_rate = out_rate
        self._step = in_rate / out_rate
        self._carry_byte = b""
        self._prev_sample: int | None = None
        self._pos = 0.0

    def process(self, data: bytes) -> bytes:
        """Resample one chunk of little-endian s16le mono PCM."""
        if not data:
            return b""
        buf = self._carry_byte + data
        if len(buf) % 2:
            self._carry_byte = buf[-1:]
            buf = buf[:-1]
        else:
            self._carry_byte = b""
        if not buf:
            return b""
        if self._in_rate == self._out_rate:
            return buf

        samples = array("h")
        samples.frombytes(buf)
        if not samples:
            return b""

        # Prepend previous tail sample so interpolation across chunk boundary is continuous.
        if self._prev_sample is not None:
            work = array("h", [self._prev_sample])
            work.extend(samples)
        else:
            work = samples

        out = array("h")
        pos = self._pos
        limit = len(work) - 1
        while pos < limit:
            idx = int(pos)
            frac = pos - idx
            s0 = work[idx]
            s1 = work[idx + 1]
            val = round(s0 + (s1 - s0) * frac)
            if val > 32767:
                val = 32767
            elif val < -32768:
                val = -32768
            out.append(val)
            pos += self._step

        self._pos = pos - limit
        self._prev_sample = work[-1]
        return out.tobytes()

    def flush(self) -> bytes:
        """Emit the final tail sample if interpolation stopped just before the end."""
        self._carry_byte = b""
        if self._in_rate == self._out_rate or self._prev_sample is None:
            self._prev_sample = None
            self._pos = 0.0
            return b""
        out = array("h")
        if self._pos < 1.0:
            out.append(self._prev_sample)
        self._prev_sample = None
        self._pos = 0.0
        return out.tobytes()


@dataclass(frozen=True)
class STTStreamOptions:
    """Validated per-take options for a streaming STT session."""

    model: str | None = None
    language: str | None = None
    keyterms: tuple[str, ...] = ()
    turn_detection: str = "server_vad"


@dataclass(frozen=True)
class DictationStreamEvent:
    """Normalized streaming transcript or error event."""

    kind: Literal["partial", "final", "error"]
    text: str = ""
    segment_id: str | None = None
    error_code: str | None = None
    message: str | None = None


@runtime_checkable
class AsyncDictationStreamHandle(Protocol):
    """Async streaming STT handle with independent receive events."""

    provider_id: str

    async def start(self) -> None:
        """Establish upstream connection and complete handshake."""
        ...

    async def feed_pcm16(self, data: bytes) -> None:
        """Feed a chunk of 16 kHz mono s16le PCM to the provider."""
        ...

    async def finish(self) -> str:
        """Commit/flush trailing audio and return remaining unemitted tail text."""
        ...

    async def close(self) -> None:
        """Close the upstream connection immediately without flushing (idempotent)."""
        ...

    def events(self) -> AsyncIterator[DictationStreamEvent]:
        """Yield normalized transcript and error events as they arrive."""
        ...


@runtime_checkable
class AsyncDictationEngine(Protocol):
    """Factory for async streaming dictation handles."""

    provider_id: str

    def create_async_stream(
        self, options: STTStreamOptions | None = None
    ) -> AsyncDictationStreamHandle:
        """Create a new async recognizer stream (not yet connected)."""
        ...


class VoiceProviderError(RuntimeError):
    """Sanitized provider failure with a stable error classification."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.safe_message = message


def classify_provider_error(
    *,
    provider: str,
    status_code: int | None = None,
    vendor_code: str | None = None,
    vendor_type: str | None = None,
) -> tuple[str, str]:
    """Map raw HTTP/vendor codes to safe, operator-actionable error messages.

    Never echoes raw vendor payloads, secrets, or tokens.
    """
    code_lower = (vendor_code or "").lower()
    type_lower = (vendor_type or "").lower()
    label = (
        "OpenAI"
        if provider == PROVIDER_OPENAI
        else ("ElevenLabs" if provider == PROVIDER_ELEVENLABS else provider)
    )

    if (
        status_code in {401, 403}
        or "auth" in code_lower
        or "api_key" in code_lower
        or "unauthorized" in code_lower
        or "forbidden" in code_lower
        or "auth" in type_lower
    ):
        return (
            "auth_failed",
            f"{label} voice authentication failed. Check the server API key configuration.",
        )
    if (
        status_code == 429
        or "rate_limit" in code_lower
        or "quota" in code_lower
        or "insufficient_quota" in code_lower
        or "rate_limit" in type_lower
        or "quota" in type_lower
    ):
        return (
            "rate_limited",
            f"{label} voice rate limit or quota exceeded. "
            "Try again shortly or check your account credits.",
        )
    if status_code == 404 or (
        "model" in code_lower
        and ("not_found" in code_lower or "invalid" in code_lower or "unsupported" in code_lower)
    ):
        return (
            "model_unavailable",
            f"The selected {label} voice model is unavailable for this account.",
        )
    if status_code is not None and status_code >= 500:
        return (
            "upstream_unavailable",
            f"{label} voice service is temporarily unavailable.",
        )
    return ("provider_error", f"{label} voice request failed.")


# Type alias for injectable WebSocket connector used by production and tests.
WsConnector = Callable[[str, dict[str, str], float], Awaitable[Any]]


async def default_ws_connect(url: str, headers: dict[str, str], open_timeout: float) -> Any:
    """Connect an async WebSocket using verified TLS for ``wss://`` endpoints."""
    import websockets

    ssl_ctx = build_tls_ssl_context(url)
    sig = inspect.signature(websockets.connect)
    kwargs: dict[str, Any] = {
        "open_timeout": open_timeout,
        "close_timeout": 3.0,
        "max_size": 4 * 1024 * 1024,
    }
    if ssl_ctx is not None:
        kwargs["ssl"] = ssl_ctx
    if "additional_headers" in sig.parameters:
        kwargs["additional_headers"] = headers
    else:
        kwargs["extra_headers"] = headers
    return await websockets.connect(url, **kwargs)


class _CloudSTTStreamBase:
    """Shared bounded queue, deduplication, and lifecycle mechanics for cloud STT."""

    provider_id: str

    def __init__(
        self,
        *,
        provider_id: str,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
        max_audio_s: float = MAX_AUDIO_SECONDS,
        ws_connector: WsConnector | None = None,
    ) -> None:
        self.provider_id = provider_id
        self._connect_timeout_s = connect_timeout_s
        self._stop_timeout_s = stop_timeout_s
        self._max_audio_bytes = int(max_audio_s * SAMPLE_RATE * 2)
        self._ws_connector = ws_connector or default_ws_connect

        self._ws: Any = None
        self._reader_task: asyncio.Task[None] | None = None
        self._queue: asyncio.Queue[DictationStreamEvent | None] = asyncio.Queue(
            maxsize=MAX_EVENT_QUEUE_SIZE
        )
        self._emitted_segments: set[str] = set()
        self._emitted_segment_order: deque[str] = deque()
        self._audio_bytes_sent = 0
        self._uncommitted_audio = False
        self._started = False
        self._stopping = False
        self._closed = False
        self._error: VoiceProviderError | None = None
        self._latest_partial = ""
        self._pending_finish_finals: list[str] = []
        self._finish_event = asyncio.Event()

    def _remember_segment(self, segment_id: str | None) -> bool:
        """Return True if *segment_id* is new; False if already finalized."""
        if not segment_id:
            return True
        if segment_id in self._emitted_segments:
            return False
        self._emitted_segments.add(segment_id)
        self._emitted_segment_order.append(segment_id)
        if len(self._emitted_segment_order) > MAX_DEDUP_SEGMENTS:
            oldest = self._emitted_segment_order.popleft()
            self._emitted_segments.discard(oldest)
        return True

    def _enqueue_event(self, event: DictationStreamEvent | None) -> None:
        """Push an event into the bounded queue without losing finals/errors."""
        if self._closed and event is not None:
            return
        try:
            self._queue.put_nowait(event)
            return
        except asyncio.QueueFull:
            pass

        # Drop superseded partial frames first; keep finals, errors, and EOF sentinel.
        if event is not None and event.kind == "partial":
            return
        retained: list[DictationStreamEvent | None] = []
        dropped = False
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if not dropped and item is not None and item.kind == "partial":
                dropped = True
                continue
            retained.append(item)
        if not dropped and retained:
            retained.pop(0)
        for item in retained:
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(item)
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(event)

    def _emit_partial(self, text: str, *, segment_id: str | None = None) -> None:
        if self._closed or self._stopping:
            return
        self._latest_partial = text
        self._enqueue_event(DictationStreamEvent(kind="partial", text=text, segment_id=segment_id))

    def _emit_final(self, text: str, *, segment_id: str | None = None) -> None:
        if self._closed:
            return
        cleaned = text.strip()
        if not cleaned:
            return
        if not self._remember_segment(segment_id):
            return
        self._latest_partial = ""
        if self._stopping:
            self._pending_finish_finals.append(cleaned)
            self._finish_event.set()
        else:
            self._enqueue_event(
                DictationStreamEvent(kind="final", text=cleaned, segment_id=segment_id)
            )

    def _emit_error(self, code: str, message: str) -> None:
        if self._closed:
            return
        self._error = VoiceProviderError(code, message)
        self._finish_event.set()
        if not self._stopping:
            self._enqueue_event(
                DictationStreamEvent(kind="error", error_code=code, message=message)
            )

    def _check_audio_budget(self, data: bytes) -> None:
        if self._error is not None:
            raise self._error
        if self._closed or self._stopping:
            return
        self._audio_bytes_sent += len(data)
        if self._audio_bytes_sent > self._max_audio_bytes:
            err = VoiceProviderError(
                "duration_limit",
                "Dictation session reached the maximum audio duration limit.",
            )
            self._error = err
            raise err

    async def events(self) -> AsyncIterator[DictationStreamEvent]:
        while True:
            event = await self._queue.get()
            if event is None:
                return
            yield event

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._finish_event.set()
        reader = self._reader_task
        self._reader_task = None
        if reader is not None and not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        ws = self._ws
        self._ws = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        self._enqueue_event(None)


class _OpenAIRealtimeSTTStream(_CloudSTTStreamBase):
    """One dictation take streamed to OpenAI Realtime transcription."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        options: STTStreamOptions,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
        ws_connector: WsConnector | None = None,
    ) -> None:
        super().__init__(
            provider_id=PROVIDER_OPENAI,
            connect_timeout_s=connect_timeout_s,
            stop_timeout_s=stop_timeout_s,
            ws_connector=ws_connector,
        )
        self._base_url = base_url
        self._api_key = api_key
        self._options = options
        self._resampler = Pcm16Resampler(in_rate=SAMPLE_RATE, out_rate=OPENAI_PCM_RATE)
        self._item_deltas: dict[str, str] = {}
        self._pending_commit_items: int = 0

    def _build_session_update(self) -> dict[str, Any]:
        transcription: dict[str, Any] = {
            "model": self._options.model or "gpt-live-transcribe",
        }
        if self._options.language:
            transcription["language"] = self._options.language
        if self._options.keyterms:
            transcription["prompt"] = ", ".join(self._options.keyterms)

        if self._options.turn_detection == "manual":
            turn_detection: dict[str, Any] | None = None
        else:
            turn_detection = {
                "type": "server_vad",
                "threshold": 0.5,
                "prefix_padding_ms": 300,
                "silence_duration_ms": 1200,
            }

        return {
            "type": "session.update",
            "session": {
                "type": "transcription",
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": OPENAI_PCM_RATE},
                        "transcription": transcription,
                        "turn_detection": turn_detection,
                    }
                },
            },
        }

    async def start(self) -> None:
        ws_base = to_websocket_base_url(self._base_url)
        url = f"{ws_base}/v1/realtime?intent=transcription"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        try:
            self._ws = await self._ws_connector(url, headers, self._connect_timeout_s)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code is None and hasattr(exc, "response"):
                status_code = getattr(exc.response, "status_code", None)
            code, msg = classify_provider_error(provider=PROVIDER_OPENAI, status_code=status_code)
            raise VoiceProviderError(code, msg) from exc

        try:
            await self._ws.send(json.dumps(self._build_session_update()))
            # Wait briefly for session.created / session.updated (or fail fast on error).
            deadline = time.monotonic() + self._connect_timeout_s
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VoiceProviderError(
                        "timeout",
                        "Timed out waiting for OpenAI transcription session handshake.",
                    )
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
                if not isinstance(raw, str):
                    continue
                event = _safe_json_loads(raw)
                if event is None:
                    continue
                etype = str(event.get("type", ""))
                if etype in {
                    "session.created",
                    "session.updated",
                    "transcription_session.created",
                    "transcription_session.updated",
                }:
                    break
                if etype == "error":
                    err_obj = event.get("error") if isinstance(event.get("error"), dict) else {}
                    code, msg = classify_provider_error(
                        provider=PROVIDER_OPENAI,
                        vendor_code=str(err_obj.get("code", "")),
                        vendor_type=str(err_obj.get("type", "")),
                    )
                    raise VoiceProviderError(code, msg)
        except Exception:
            await self.close()
            raise

        self._started = True
        self._reader_task = asyncio.create_task(
            self._read_loop(), name="omnigent-openai-stt-reader"
        )

    async def _read_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            while not self._closed:
                raw = await ws.recv()
                if self._closed:
                    return
                if not isinstance(raw, str):
                    continue
                event = _safe_json_loads(raw)
                if event is None:
                    continue
                self._handle_vendor_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - network drop or close ends the take cleanly
            if not self._closed and not self._stopping:
                self._emit_error(
                    "connection_failed",
                    "OpenAI transcription connection closed unexpectedly.",
                )
        finally:
            self._finish_event.set()
            self._enqueue_event(None)

    def _handle_vendor_event(self, event: Mapping[str, Any]) -> None:
        etype = str(event.get("type", ""))
        if etype == "conversation.item.input_audio_transcription.delta":
            item_id = str(event.get("item_id") or "")
            delta = str(event.get("delta") or "")
            if not delta:
                return
            accumulated = self._item_deltas.get(item_id, "") + delta
            self._item_deltas[item_id] = accumulated
            self._emit_partial(accumulated.strip(), segment_id=item_id or None)
            return

        if etype == "conversation.item.input_audio_transcription.completed":
            item_id = str(event.get("item_id") or "")
            transcript = str(event.get("transcript") or "")
            self._item_deltas.pop(item_id, None)
            self._uncommitted_audio = False
            if self._pending_commit_items > 0:
                self._pending_commit_items -= 1
            self._emit_final(transcript, segment_id=item_id or None)
            return

        if etype == "input_audio_buffer.committed":
            self._uncommitted_audio = False
            if self._stopping:
                self._pending_commit_items += 1
            return

        if etype == "conversation.item.input_audio_transcription.failed":
            err_obj = event.get("error") if isinstance(event.get("error"), dict) else {}
            code, msg = classify_provider_error(
                provider=PROVIDER_OPENAI,
                vendor_code=str(err_obj.get("code", "")),
                vendor_type=str(err_obj.get("type", "")),
            )
            self._emit_error(code, msg)
            return

        if etype == "error":
            err_obj = event.get("error") if isinstance(event.get("error"), dict) else {}
            vendor_code = str(err_obj.get("code", ""))
            # Committing an empty buffer on stop is harmless when VAD already committed.
            if self._stopping and "empty" in vendor_code.lower():
                self._finish_event.set()
                return
            code, msg = classify_provider_error(
                provider=PROVIDER_OPENAI,
                vendor_code=vendor_code,
                vendor_type=str(err_obj.get("type", "")),
            )
            self._emit_error(code, msg)

    async def feed_pcm16(self, data: bytes) -> None:
        self._check_audio_budget(data)
        if not data or self._closed or self._stopping or self._ws is None:
            return
        resampled = self._resampler.process(data)
        if not resampled:
            return
        payload = {
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(resampled).decode("ascii"),
        }
        try:
            await self._ws.send(json.dumps(payload))
            self._uncommitted_audio = True
        except Exception as exc:
            self._emit_error(
                "connection_failed", "Failed to stream audio to OpenAI transcription."
            )
            raise VoiceProviderError(
                "connection_failed", "Failed to stream audio to OpenAI transcription."
            ) from exc

    async def finish(self) -> str:
        if self._closed:
            return ""
        self._stopping = True
        ws = self._ws
        if ws is not None:
            tail_pcm = self._resampler.flush()
            if tail_pcm:
                with contextlib.suppress(Exception):
                    await ws.send(
                        json.dumps(
                            {
                                "type": "input_audio_buffer.append",
                                "audio": base64.b64encode(tail_pcm).decode("ascii"),
                            }
                        )
                    )
                    self._uncommitted_audio = True
            if self._uncommitted_audio:
                self._finish_event.clear()
                with contextlib.suppress(Exception):
                    await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                    await asyncio.wait_for(self._finish_event.wait(), timeout=self._stop_timeout_s)
        # Preserve any pending finals received during stop, or the last unfinalized partial.
        parts = list(self._pending_finish_finals)
        self._pending_finish_finals.clear()
        if not parts and self._latest_partial.strip():
            parts.append(self._latest_partial.strip())
        self._latest_partial = ""
        await self.close()
        return " ".join(p for p in parts if p).strip()


class _ElevenLabsScribeSTTStream(_CloudSTTStreamBase):
    """One dictation take streamed to ElevenLabs Scribe Realtime."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        options: STTStreamOptions,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
        ws_connector: WsConnector | None = None,
    ) -> None:
        super().__init__(
            provider_id=PROVIDER_ELEVENLABS,
            connect_timeout_s=connect_timeout_s,
            stop_timeout_s=stop_timeout_s,
            ws_connector=ws_connector,
        )
        self._base_url = base_url
        self._api_key = api_key
        self._options = options
        self._carry_byte = b""
        self._sent_first_chunk = False
        self._segment_counter = 0

    def _build_url(self) -> str:
        ws_base = to_websocket_base_url(self._base_url)
        commit_strategy = "manual" if self._options.turn_detection == "manual" else "vad"
        params: dict[str, str] = {
            "model_id": self._options.model or "scribe_v3_live",
            "audio_format": "pcm_16000",
            "commit_strategy": commit_strategy,
        }
        if self._options.language:
            params["language_code"] = self._options.language.split("-", 1)[0].lower()
        return f"{ws_base}/v1/speech-to-text/realtime?{urlencode(params)}"

    async def start(self) -> None:
        url = self._build_url()
        headers = {"xi-api-key": self._api_key}
        try:
            self._ws = await self._ws_connector(url, headers, self._connect_timeout_s)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code is None and hasattr(exc, "response"):
                status_code = getattr(exc.response, "status_code", None)
            code, msg = classify_provider_error(
                provider=PROVIDER_ELEVENLABS, status_code=status_code
            )
            raise VoiceProviderError(code, msg) from exc

        try:
            deadline = time.monotonic() + self._connect_timeout_s
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VoiceProviderError(
                        "timeout",
                        "Timed out waiting for ElevenLabs transcription handshake.",
                    )
                raw = await asyncio.wait_for(self._ws.recv(), timeout=remaining)
                if not isinstance(raw, str):
                    continue
                event = _safe_json_loads(raw)
                if event is None:
                    continue
                mtype = str(event.get("message_type") or event.get("type") or "")
                if mtype == "session_started":
                    break
                if mtype in {
                    "auth_error",
                    "quota_exceeded",
                    "rate_limited",
                    "input_error",
                    "error",
                }:
                    code, msg = classify_provider_error(
                        provider=PROVIDER_ELEVENLABS,
                        vendor_code=mtype,
                        vendor_type=mtype,
                    )
                    raise VoiceProviderError(code, msg)
        except Exception:
            await self.close()
            raise

        self._started = True
        self._reader_task = asyncio.create_task(
            self._read_loop(), name="omnigent-elevenlabs-stt-reader"
        )

    async def _read_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            while not self._closed:
                raw = await ws.recv()
                if self._closed:
                    return
                if not isinstance(raw, str):
                    continue
                event = _safe_json_loads(raw)
                if event is None:
                    continue
                self._handle_vendor_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - network drop ends the take cleanly
            if not self._closed and not self._stopping:
                self._emit_error(
                    "connection_failed",
                    "ElevenLabs transcription connection closed unexpectedly.",
                )
        finally:
            self._finish_event.set()
            self._enqueue_event(None)

    def _handle_vendor_event(self, event: Mapping[str, Any]) -> None:
        mtype = str(event.get("message_type") or event.get("type") or "")
        if mtype == "partial_transcript":
            # ElevenLabs partials are full replacement previews for the active segment.
            text = str(event.get("text") or "").strip()
            self._emit_partial(text)
            return

        if mtype in {"committed_transcript", "committed_transcript_with_timestamps"}:
            text = str(event.get("text") or "").strip()
            self._uncommitted_audio = False
            seg_id_raw = event.get("segment_id") or event.get("commit_id")
            if seg_id_raw is not None:
                segment_id = str(seg_id_raw)
            else:
                self._segment_counter += 1
                segment_id = f"el-{self._segment_counter}-{text}"
            self._emit_final(text, segment_id=segment_id)
            return

        if mtype in {
            "auth_error",
            "quota_exceeded",
            "rate_limited",
            "input_error",
            "transcriber_error",
            "commit_throttled",
            "error",
        }:
            code, msg = classify_provider_error(
                provider=PROVIDER_ELEVENLABS,
                vendor_code=mtype,
                vendor_type=mtype,
            )
            self._emit_error(code, msg)

    async def feed_pcm16(self, data: bytes) -> None:
        self._check_audio_budget(data)
        if not data or self._closed or self._stopping or self._ws is None:
            return
        buf = self._carry_byte + data
        if len(buf) % 2:
            self._carry_byte = buf[-1:]
            buf = buf[:-1]
        else:
            self._carry_byte = b""
        if not buf:
            return

        payload: dict[str, Any] = {
            "message_type": "input_audio_chunk",
            "audio_base_64": base64.b64encode(buf).decode("ascii"),
            "sample_rate": ELEVENLABS_PCM_RATE,
        }
        if not self._sent_first_chunk and self._options.keyterms:
            payload["previous_text"] = ", ".join(self._options.keyterms)
        self._sent_first_chunk = True

        try:
            await self._ws.send(json.dumps(payload))
            self._uncommitted_audio = True
        except Exception as exc:
            self._emit_error(
                "connection_failed", "Failed to stream audio to ElevenLabs transcription."
            )
            raise VoiceProviderError(
                "connection_failed", "Failed to stream audio to ElevenLabs transcription."
            ) from exc

    async def finish(self) -> str:
        if self._closed:
            return ""
        self._stopping = True
        ws = self._ws
        if ws is not None and self._uncommitted_audio:
            self._finish_event.clear()
            with contextlib.suppress(Exception):
                await ws.send(
                    json.dumps(
                        {
                            "message_type": "input_audio_chunk",
                            "audio_base_64": "",
                            "commit": True,
                            "sample_rate": ELEVENLABS_PCM_RATE,
                        }
                    )
                )
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(self._finish_event.wait(), timeout=self._stop_timeout_s)
        parts = list(self._pending_finish_finals)
        self._pending_finish_finals.clear()
        if not parts and self._latest_partial.strip():
            parts.append(self._latest_partial.strip())
        self._latest_partial = ""
        await self.close()
        return " ".join(p for p in parts if p).strip()


class OpenAIRealtimeSTTEngine:
    """Async streaming STT engine backed by OpenAI Realtime Transcription."""

    provider_id = PROVIDER_OPENAI

    def __init__(
        self,
        config: CloudProviderConfig,
        *,
        ws_connector: WsConnector | None = None,
    ) -> None:
        self._config = config
        self._ws_connector = ws_connector

    def create_async_stream(
        self, options: STTStreamOptions | None = None
    ) -> _OpenAIRealtimeSTTStream:
        api_key = self._config.resolve_api_key()
        if not api_key:
            raise VoiceProviderError(
                "auth_failed", "OpenAI API key is not configured on the server."
            )
        resolved = _resolve_stt_options(self._config, options)
        return _OpenAIRealtimeSTTStream(
            base_url=self._config.base_url,
            api_key=api_key,
            options=resolved,
            connect_timeout_s=self._config.timeout_s,
            ws_connector=self._ws_connector,
        )


class ElevenLabsScribeSTTEngine:
    """Async streaming STT engine backed by ElevenLabs Scribe Realtime."""

    provider_id = PROVIDER_ELEVENLABS

    def __init__(
        self,
        config: CloudProviderConfig,
        *,
        ws_connector: WsConnector | None = None,
    ) -> None:
        self._config = config
        self._ws_connector = ws_connector

    def create_async_stream(
        self, options: STTStreamOptions | None = None
    ) -> _ElevenLabsScribeSTTStream:
        api_key = self._config.resolve_api_key()
        if not api_key:
            raise VoiceProviderError(
                "auth_failed", "ElevenLabs API key is not configured on the server."
            )
        resolved = _resolve_stt_options(self._config, options)
        return _ElevenLabsScribeSTTStream(
            base_url=self._config.base_url,
            api_key=api_key,
            options=resolved,
            connect_timeout_s=self._config.timeout_s,
            ws_connector=self._ws_connector,
        )


def _resolve_stt_options(
    config: CloudProviderConfig,
    options: STTStreamOptions | None,
) -> STTStreamOptions:
    requested_model = options.model.strip() if options and options.model else ""
    if requested_model and requested_model not in config.stt_models:
        raise VoiceProviderError(
            "model_unavailable",
            f"Model {requested_model!r} is not enabled for {config.provider_id} transcription.",
        )
    model = requested_model or config.default_stt_model
    language = normalize_language(options.language) if options else None
    keyterms = normalize_keyterms(options.keyterms) if options else ()
    turn_detection = (
        options.turn_detection
        if options and options.turn_detection in {"server_vad", "manual"}
        else "server_vad"
    )
    return STTStreamOptions(
        model=model,
        language=language,
        keyterms=keyterms,
        turn_detection=turn_detection,
    )


def _safe_json_loads(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def resolve_cloud_stt_engine(
    provider: str,
    *,
    server_config: Mapping[str, Any] | None = None,
    ws_connector: WsConnector | None = None,
) -> AsyncDictationEngine:
    """Resolve an authorized cloud STT engine for *provider* (fail closed)."""
    cfg: VoiceServerConfig = load_voice_config(server_config)
    if provider == PROVIDER_OPENAI:
        assert cfg.openai is not None
        ok, reason = cfg.openai.availability(
            voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud
        )
        if not ok:
            raise VoiceProviderError(
                reason or "unavailable", f"OpenAI transcription unavailable: {reason}"
            )
        return OpenAIRealtimeSTTEngine(cfg.openai, ws_connector=ws_connector)
    if provider == PROVIDER_ELEVENLABS:
        assert cfg.elevenlabs is not None
        ok, reason = cfg.elevenlabs.availability(
            voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud
        )
        if not ok:
            raise VoiceProviderError(
                reason or "unavailable", f"ElevenLabs transcription unavailable: {reason}"
            )
        return ElevenLabsScribeSTTEngine(cfg.elevenlabs, ws_connector=ws_connector)
    raise VoiceProviderError("unsupported_provider", f"Unknown cloud STT provider: {provider!r}")


def _openai_stt_available() -> tuple[bool, str | None]:
    cfg = load_voice_config()
    assert cfg.openai is not None
    return cfg.openai.availability(voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud)


def _elevenlabs_stt_available() -> tuple[bool, str | None]:
    cfg = load_voice_config()
    assert cfg.elevenlabs is not None
    return cfg.elevenlabs.availability(voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud)


def register_cloud_stt_engines() -> None:
    """Register OpenAI and ElevenLabs STT adapters into the shared dictation registry."""
    from omnigent.server.dictation import register_engine

    register_engine(
        PROVIDER_OPENAI,
        lambda: resolve_cloud_stt_engine(PROVIDER_OPENAI),  # type: ignore[arg-type,return-value]
        available=_openai_stt_available,
    )
    register_engine(
        PROVIDER_ELEVENLABS,
        lambda: resolve_cloud_stt_engine(PROVIDER_ELEVENLABS),  # type: ignore[arg-type,return-value]
        available=_elevenlabs_stt_available,
    )
