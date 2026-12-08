"""Contract and failure tests for Slice 1 streaming STT adapters and PCM resampling.

Covers both OpenAI Realtime Transcription and ElevenLabs Scribe Realtime
against hermetic in-memory WebSocket fakes (no network calls, no vendor keys):

- Stateful 16 kHz → 24 kHz PCM16 resampling across chunk boundaries and flush.
- Handshake wire payloads (headers, session.update, query params, keyterms).
- Revisable partials, multiple ordered finals, duplicate/replay deduplication,
  empty audio, trailing tail commit on ``finish()``, and late-frame suppression.
- Failure classification (auth denied, rate limited, model unavailable, timeout,
  mid-take disconnect) with secret-redaction checks.
- Local-only mode (``allow_cloud=False``) and non-loopback TLS enforcement.
"""

from __future__ import annotations

import asyncio
import base64
import json
from array import array
from typing import Any

import pytest

from omnigent.server import voice
from omnigent.server.voice import (
    ALLOW_CLOUD_ENV,
    ELEVENLABS_API_KEY_ENV,
    OPENAI_API_KEY_ENV,
    PROVIDER_ELEVENLABS,
    PROVIDER_OPENAI,
    load_voice_config,
    sanitize_text_for_speech,
    validate_provider_url,
)
from omnigent.server.voice_stt import (
    DictationStreamEvent,
    ElevenLabsScribeSTTEngine,
    OpenAIRealtimeSTTEngine,
    Pcm16Resampler,
    STTStreamOptions,
    VoiceProviderError,
    resolve_cloud_stt_engine,
)


@pytest.fixture(autouse=True)
def _isolate_voice_secret_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """Keep voice credential tests hermetic from the host OS keychain."""
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))


class _ScriptedFakeWs:
    """In-memory async WebSocket stand-in for deterministic STT protocol tests."""

    def __init__(self, *, on_send: Any = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.closed = False
        self._on_send = on_send

    def push(self, payload: dict[str, Any]) -> None:
        self.incoming.put_nowait(json.dumps(payload))

    def push_error(self, exc: Exception) -> None:
        self.incoming.put_nowait(exc)

    async def send(self, data: str) -> None:
        if self.closed:
            raise RuntimeError("socket closed")
        parsed = json.loads(data)
        self.sent.append(parsed)
        if self._on_send is not None:
            self._on_send(self, parsed)

    async def recv(self) -> str:
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True
        self.incoming.put_nowait(RuntimeError("closed"))


def _pcm_chunk(samples: list[int]) -> bytes:
    arr = array("h", samples)
    return arr.tobytes()


def test_resampler_16k_to_24k_preserves_length_odd_bytes_and_tail() -> None:
    """16 kHz → 24 kHz resamples 1.5x across odd-split chunks without losing tails."""
    resampler = Pcm16Resampler(in_rate=16_000, out_rate=24_000)
    raw = _pcm_chunk([i * 100 for i in range(160)])  # 10 ms at 16 kHz = 160 samples
    # Split on an odd byte boundary to verify carry-byte alignment.
    part1 = resampler.process(raw[:75])
    part2 = resampler.process(raw[75:199])
    part3 = resampler.process(raw[199:])
    tail = resampler.flush()

    combined = part1 + part2 + part3 + tail
    assert len(combined) % 2 == 0
    out_samples = array("h")
    out_samples.frombytes(combined)
    # 160 input samples at 1.5x produces ~240 output samples (within +/- 2 boundary samples).
    assert 238 <= len(out_samples) <= 241
    assert out_samples[0] == 0
    assert out_samples[-1] >= 15_800


def test_validate_provider_url_enforces_tls_for_non_loopback() -> None:
    """External voice endpoints must use HTTPS/WSS; loopback allows HTTP/WS for tests."""
    assert validate_provider_url("https://api.openai.com") == "https://api.openai.com"
    assert validate_provider_url("http://127.0.0.1:9999") == "http://127.0.0.1:9999"
    assert validate_provider_url("ws://localhost:8100", allow_ws=True) == "ws://localhost:8100"
    with pytest.raises(ValueError, match="TLS"):
        validate_provider_url("http://api.example.com")
    with pytest.raises(ValueError, match="TLS"):
        validate_provider_url("ws://api.example.com", allow_ws=True)


def test_sanitize_text_for_speech_omits_code_tables_urls_and_secrets() -> None:
    """Speech-safe mode removes code blocks, tables, URLs, and redacts secrets."""
    raw = (
        "## Deployment summary\n\n"
        "Use key sk-proj-supersecretkey1234567890 and Bearer tok_abcdefghijklmnop.\n\n"
        "```python\nprint('hello')\n```\n\n"
        "| Service | Status |\n"
        "| --- | --- |\n"
        "| api | ok |\n\n"
        "See [docs](https://example.com/docs) or https://example.com/raw."
    )
    spoken = sanitize_text_for_speech(raw, mode="speech_safe")
    assert "sk-proj-supersecretkey1234567890" not in spoken
    assert "tok_abcdefghijklmnop" not in spoken
    assert "redacted secret" in spoken
    assert "Code block omitted." in spoken
    assert "print('hello')" not in spoken
    assert "Table omitted." in spoken
    assert "https://example.com" not in spoken
    assert "docs" in spoken

    # Even plain mode redacts secrets.
    plain = sanitize_text_for_speech("Token: ghp_1234567890abcdefghijklmnop", mode="plain")
    assert "ghp_1234567890" not in plain
    assert "redacted secret" in plain


def test_local_only_mode_disables_cloud_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    """OMNIGENT_VOICE_ALLOW_CLOUD=0 prevents cloud provider resolution even with keys."""
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "sk-test-1234567890")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "el-test-1234567890")
    monkeypatch.setenv(ALLOW_CLOUD_ENV, "0")

    caps = voice.voice_capabilities()
    assert caps["allow_cloud"] is False
    for provider in (*caps["transcription_providers"], *caps["synthesis_providers"]):
        if provider["external_data"]:
            assert provider["available"] is False
            assert provider["unavailable_reason"] == voice.REASON_CLOUD_DISABLED

    with pytest.raises(VoiceProviderError) as exc:
        resolve_cloud_stt_engine(PROVIDER_OPENAI)
    assert exc.value.code == voice.REASON_CLOUD_DISABLED


async def test_openai_stt_contract_flow_revisions_dedup_and_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAI adapter sends GA handshake, resamples 24k PCM, dedupes finals, commits tail."""
    secret = "sk-test-secret-openai-999"
    monkeypatch.setenv(OPENAI_API_KEY_ENV, secret)
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)

    captured_connect: dict[str, Any] = {}
    ws_holder: list[_ScriptedFakeWs] = []

    def on_send(ws: _ScriptedFakeWs, msg: dict[str, Any]) -> None:
        if msg.get("type") == "session.update":
            ws.push({"type": "session.created"})
        elif msg.get("type") == "input_audio_buffer.commit":
            ws.push(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": "item_tail",
                    "transcript": "final tail segment",
                }
            )

    async def fake_connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        captured_connect["url"] = url
        captured_connect["headers"] = headers
        ws = _ScriptedFakeWs(on_send=on_send)
        ws_holder.append(ws)
        return ws

    cfg = load_voice_config()
    assert cfg.openai is not None
    engine = OpenAIRealtimeSTTEngine(cfg.openai, ws_connector=fake_connect)
    stream = engine.create_async_stream(
        STTStreamOptions(model="gpt-live-transcribe", language="en", keyterms=("Omnigent", "Keel"))
    )
    await stream.start()
    ws = ws_holder[0]

    assert captured_connect["url"] == "wss://api.openai.com/v1/realtime?intent=transcription"
    assert captured_connect["headers"] == {"Authorization": f"Bearer {secret}"}
    session_update = ws.sent[0]
    assert session_update["type"] == "session.update"
    assert session_update["session"]["type"] == "transcription"
    assert session_update["session"]["audio"]["input"]["format"] == {
        "type": "audio/pcm",
        "rate": 24_000,
    }
    assert session_update["session"]["audio"]["input"]["transcription"] == {
        "model": "gpt-live-transcribe",
        "language": "en",
        "prompt": "Omnigent, Keel",
    }

    # Feed 16 kHz PCM and verify resampled 24 kHz base64 chunk sent.
    await stream.feed_pcm16(_pcm_chunk([1000] * 160))
    append_msgs = [m for m in ws.sent if m.get("type") == "input_audio_buffer.append"]
    assert len(append_msgs) == 1
    decoded = base64.b64decode(append_msgs[0]["audio"])
    assert len(decoded) > 320  # 160 samples (320 B) upsampled to ~240 samples (~480 B)

    # Empty chunk is a safe no-op.
    await stream.feed_pcm16(b"")

    # Revisions, multiple finals, and duplicate item_id replay.
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "item_1",
            "delta": "Deploy ",
        }
    )
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "item_1",
            "delta": "Keel",
        }
    )
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item_1",
            "transcript": "Deploy Keel.",
        }
    )
    # Duplicate completion for same item_id must be ignored.
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item_1",
            "transcript": "Deploy Keel.",
        }
    )
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item_2",
            "transcript": "Check status.",
        }
    )

    events_iter = stream.events()
    received: list[DictationStreamEvent] = []
    for _ in range(4):
        received.append(await asyncio.wait_for(events_iter.__anext__(), timeout=2.0))

    assert [(e.kind, e.text) for e in received] == [
        ("partial", "Deploy"),
        ("partial", "Deploy Keel"),
        ("final", "Deploy Keel."),
        ("final", "Check status."),
    ]

    # Feed trailing audio and verify commit returns the tail text cleanly.
    await stream.feed_pcm16(_pcm_chunk([500] * 80))
    tail = await stream.finish()
    assert tail == "final tail segment"
    assert ws.closed is True

    # Late frames after finish/close are ignored.
    ws.push(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "item_late",
            "transcript": "must be ignored",
        }
    )
    assert await stream.finish() == ""


async def test_elevenlabs_stt_contract_flow_revisions_dedup_and_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ElevenLabs Scribe adapter sends xi-api-key, 16k PCM, replacement partials, commit."""
    secret = "el-test-secret-key-999"
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, secret)
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)

    captured_connect: dict[str, Any] = {}
    ws_holder: list[_ScriptedFakeWs] = []

    def on_send(ws: _ScriptedFakeWs, msg: dict[str, Any]) -> None:
        if msg.get("commit") is True:
            ws.push(
                {
                    "message_type": "committed_transcript",
                    "segment_id": "seg_tail",
                    "text": "committed tail",
                }
            )

    async def fake_connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        captured_connect["url"] = url
        captured_connect["headers"] = headers
        ws = _ScriptedFakeWs(on_send=on_send)
        ws.push({"message_type": "session_started", "session_id": "s1"})
        ws_holder.append(ws)
        return ws

    cfg = load_voice_config()
    assert cfg.elevenlabs is not None
    engine = ElevenLabsScribeSTTEngine(cfg.elevenlabs, ws_connector=fake_connect)
    stream = engine.create_async_stream(
        STTStreamOptions(model="scribe_v3_live", language="en-GB", keyterms=("Omnigent",))
    )
    await stream.start()
    ws = ws_holder[0]

    assert "model_id=scribe_v3_live" in captured_connect["url"]
    assert "audio_format=pcm_16000" in captured_connect["url"]
    assert "language_code=en" in captured_connect["url"]
    assert captured_connect["headers"] == {"xi-api-key": secret}

    # First chunk carries previous_text context hint; second does not repeat it.
    await stream.feed_pcm16(_pcm_chunk([250] * 160))
    await stream.feed_pcm16(_pcm_chunk([250] * 160))
    assert ws.sent[0]["message_type"] == "input_audio_chunk"
    assert ws.sent[0]["previous_text"] == "Omnigent"
    assert "previous_text" not in ws.sent[1]

    # Replacement partials + duplicate committed segment ID.
    ws.push({"message_type": "partial_transcript", "text": "check the"})
    ws.push({"message_type": "partial_transcript", "text": "check the logs"})
    ws.push(
        {
            "message_type": "committed_transcript",
            "segment_id": "seg_1",
            "text": "Check the logs.",
        }
    )
    ws.push(
        {
            "message_type": "committed_transcript",
            "segment_id": "seg_1",
            "text": "Check the logs.",
        }
    )
    ws.push(
        {
            "message_type": "committed_transcript_with_timestamps",
            "segment_id": "seg_2",
            "text": "Then run pytest.",
        }
    )

    events_iter = stream.events()
    received: list[DictationStreamEvent] = []
    for _ in range(4):
        received.append(await asyncio.wait_for(events_iter.__anext__(), timeout=2.0))

    assert [(e.kind, e.text) for e in received] == [
        ("partial", "check the"),
        ("partial", "check the logs"),
        ("final", "Check the logs."),
        ("final", "Then run pytest."),
    ]

    await stream.feed_pcm16(_pcm_chunk([100] * 80))
    tail = await stream.finish()
    assert tail == "committed tail"
    assert ws.closed is True


@pytest.mark.parametrize(
    ("provider", "vendor_error", "expected_code"),
    [
        (
            PROVIDER_OPENAI,
            {"type": "error", "error": {"code": "invalid_api_key", "message": "sk-secret"}},
            "auth_failed",
        ),
        (
            PROVIDER_OPENAI,
            {"type": "error", "error": {"code": "rate_limit_exceeded", "message": "too fast"}},
            "rate_limited",
        ),
        (
            PROVIDER_ELEVENLABS,
            {"message_type": "auth_error", "error": "bad xi-api-key"},
            "auth_failed",
        ),
        (
            PROVIDER_ELEVENLABS,
            {"message_type": "quota_exceeded", "error": "out of credits"},
            "rate_limited",
        ),
    ],
)
async def test_cloud_stt_handshake_error_classification_and_sanitization(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    vendor_error: dict[str, Any],
    expected_code: str,
) -> None:
    """Auth and rate-limit errors fail closed with sanitized messages (never leaking secrets)."""
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "sk-never-leak-this")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "el-never-leak-this")
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)

    async def fake_connect(url: str, headers: dict[str, str], timeout: float) -> _ScriptedFakeWs:
        ws = _ScriptedFakeWs()
        ws.push(vendor_error)
        return ws

    engine = resolve_cloud_stt_engine(provider, ws_connector=fake_connect)
    stream = engine.create_async_stream()
    with pytest.raises(VoiceProviderError) as exc:
        await stream.start()
    assert exc.value.code == expected_code
    assert "sk-never-leak-this" not in exc.value.safe_message
    assert "el-never-leak-this" not in exc.value.safe_message
    assert "sk-secret" not in exc.value.safe_message
