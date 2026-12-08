"""Route and integration tests for voice capabilities, cloud dictation WS, TTS, and settings."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.server import voice
from omnigent.server.dictation import ENGINE_ENV, MODEL_DIR_ENV, FakeDictationEngine
from omnigent.server.routes.dictation import create_dictation_router
from omnigent.server.routes.voice import create_voice_router
from omnigent.server.voice import (
    ALLOW_CLOUD_ENV,
    ELEVENLABS_API_KEY_ENV,
    OPENAI_API_KEY_ENV,
    PROVIDER_ELEVENLABS,
    PROVIDER_FAKE,
    PROVIDER_OPENAI,
    load_voice_config,
)
from omnigent.server.voice_stt import DictationStreamEvent, STTStreamOptions
from omnigent.server.voice_tts import (
    ElevenLabsTTSEngine,
    FakeTTSEngine,
    OpenAITTSEngine,
    SynthesisRequest,
)
from omnigent.stores.user_settings_store import UserSettingsStore


class _NoIdentityAuthProvider:
    def get_user_id(self, request: object) -> None:
        del request
        return


class _FixedUserAuthProvider:
    def __init__(self, user_id: str) -> None:
        self._user_id = user_id

    def get_user_id(self, request: object) -> str:
        del request
        return self._user_id


class _StubPermissionStore:
    def __init__(self, admins: set[str]) -> None:
        self._admins = admins

    def is_admin(self, user_id: str) -> bool:
        return user_id in self._admins


@pytest.fixture(autouse=True)
def _isolate_voice_secret_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep voice credential tests hermetic from the host OS keychain."""
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))


class _FakeAsyncSTTStream:
    """In-memory AsyncDictationStreamHandle for route-level WS contract tests."""

    def __init__(self, provider_id: str, options: STTStreamOptions | None) -> None:
        self.provider_id = provider_id
        self.options = options
        self.closed = False
        self.bytes_seen = 0
        self._queue: asyncio.Queue[DictationStreamEvent | None] = asyncio.Queue()

    async def start(self) -> None:
        return None

    async def feed_pcm16(self, data: bytes) -> None:
        self.bytes_seen += len(data)
        if self.bytes_seen == 3200:
            await self._queue.put(DictationStreamEvent(kind="partial", text="hello"))
        elif self.bytes_seen >= 6400:
            await self._queue.put(DictationStreamEvent(kind="final", text="Hello world."))

    async def finish(self) -> str:
        await self._queue.put(None)
        return "trailing words"

    async def close(self) -> None:
        self.closed = True
        await self._queue.put(None)

    async def events(self) -> AsyncIterator[DictationStreamEvent]:
        while True:
            ev = await self._queue.get()
            if ev is None:
                return
            yield ev


class _FakeAsyncSTTEngine:
    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id
        self.last_stream: _FakeAsyncSTTStream | None = None

    def create_async_stream(self, options: STTStreamOptions | None = None) -> _FakeAsyncSTTStream:
        self.last_stream = _FakeAsyncSTTStream(self.provider_id, options)
        return self.last_stream


async def test_info_exposes_sanitized_voice_capabilities_without_secrets(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """GET /v1/info includes voice capabilities, keeps local default, and never leaks keys."""
    monkeypatch.setenv(MODEL_DIR_ENV, str(tmp_path))
    monkeypatch.delenv(ENGINE_ENV, raising=False)
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "sk-super-secret-do-not-expose")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "el-super-secret-do-not-expose")
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)

    resp = await client.get("/v1/info")
    assert resp.status_code == 200
    raw_text = resp.text
    assert "sk-super-secret-do-not-expose" not in raw_text
    assert "el-super-secret-do-not-expose" not in raw_text

    body = resp.json()
    # Default dictation_available stays False when local sherpa models aren't installed.
    assert body["dictation_available"] is False
    voice_info = body["voice"]
    assert voice_info["enabled"] is True
    assert voice_info["allow_cloud"] is True
    assert voice_info["default_profile"] == "local"

    stt_by_id = {p["id"]: p for p in voice_info["transcription_providers"]}
    assert stt_by_id["openai"]["available"] is True
    assert stt_by_id["openai"]["external_data"] is True
    assert "gpt-live-transcribe" in stt_by_id["openai"]["models"]
    assert stt_by_id["elevenlabs"]["available"] is True
    assert "scribe_v3_live" in stt_by_id["elevenlabs"]["models"]
    assert stt_by_id["sherpa"]["available"] is False

    tts_by_id = {p["id"]: p for p in voice_info["synthesis_providers"]}
    assert tts_by_id["browser"]["available"] is True
    assert tts_by_id["openai"]["available"] is True
    assert tts_by_id["elevenlabs"]["available"] is True


@pytest.mark.parametrize("provider", [PROVIDER_OPENAI, PROVIDER_ELEVENLABS])
def test_dictation_ws_routes_opt_in_cloud_provider_and_options(provider: str) -> None:
    """WS /v1/dictation/stream?provider=... streams async partials, finals, and stop tail."""
    engine = _FakeAsyncSTTEngine(provider)
    app = FastAPI()
    app.include_router(
        create_dictation_router(
            engine_provider=FakeDictationEngine,
            cloud_engine_resolver=lambda requested: engine,
        ),
        prefix="/v1",
    )

    with (
        TestClient(app) as tc,
        tc.websocket_connect(
            f"/v1/dictation/stream?provider={provider}&language=en&keyterms=Omnigent,Keel"
        ) as ws,
    ):
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        ws.send_bytes(b"\x00" * 3200)
        assert json.loads(ws.receive_text()) == {"type": "partial", "text": "hello"}
        ws.send_bytes(b"\x00" * 3200)
        assert json.loads(ws.receive_text()) == {"type": "final", "text": "Hello world."}
        ws.send_text(json.dumps({"type": "stop"}))
        assert json.loads(ws.receive_text()) == {"type": "stopped", "text": "trailing words"}

    assert engine.last_stream is not None
    assert engine.last_stream.closed is True
    assert engine.last_stream.options is not None
    assert engine.last_stream.options.language == "en"
    assert engine.last_stream.options.keyterms == ("Omnigent", "Keel")


def test_dictation_ws_rejects_unknown_provider_and_disabled_cloud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown or disabled providers fail closed without falling back to another engine."""
    monkeypatch.setenv(ALLOW_CLOUD_ENV, "0")
    app = FastAPI()
    app.include_router(create_dictation_router(engine_provider=FakeDictationEngine), prefix="/v1")

    with TestClient(app) as tc:
        with tc.websocket_connect("/v1/dictation/stream?provider=openai") as ws:
            frame = json.loads(ws.receive_text())
            assert frame["type"] == "error"
            assert "cloud_disabled" in frame["message"] or "unavailable" in frame["message"]

        with tc.websocket_connect("/v1/dictation/stream?provider=evil-url-provider") as ws:
            frame = json.loads(ws.receive_text())
            assert frame["type"] == "error"


def test_voice_tts_route_streams_sanitized_audio_and_enforces_auth() -> None:
    """POST /v1/voice/tts streams audio, sanitizes speech text, and rejects unauthed callers."""
    fake_tts = FakeTTSEngine()
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("user-1"),
            tts_provider_resolver=lambda pid: fake_tts,
        ),
        prefix="/v1",
    )

    with TestClient(app) as tc:
        resp = tc.post(
            "/v1/voice/tts",
            json={
                "provider": PROVIDER_FAKE,
                "text": "Done! Token sk-proj-secretvalue1234567890.\n```py\nsecret()\n```",
                "speed": 1.1,
            },
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("audio/wav")
        assert resp.headers["cache-control"] == "no-store"
        assert resp.content.startswith(b"RIFF")
        assert fake_tts.last_sanitized_text is not None
        assert "sk-proj-secretvalue1234567890" not in fake_tts.last_sanitized_text
        assert "Code block omitted." in fake_tts.last_sanitized_text

        # Browser provider is client-side only; server rejects cleanly.
        bad = tc.post("/v1/voice/tts", json={"provider": "browser", "text": "Hello"})
        assert bad.status_code == 400

    from omnigent.errors import ErrorCode, OmnigentError

    unauthed_app = FastAPI()
    unauthed_app.include_router(
        create_voice_router(auth_provider=_NoIdentityAuthProvider()), prefix="/v1"
    )
    with TestClient(unauthed_app, raise_server_exceptions=True) as tc:
        for call in (
            lambda: tc.get("/v1/voice/capabilities"),
            lambda: tc.post("/v1/voice/tts", json={"provider": "openai", "text": "Hi"}),
            lambda: tc.get("/v1/settings/voice"),
        ):
            with pytest.raises(OmnigentError) as exc:
                call()
            assert exc.value.code == ErrorCode.UNAUTHORIZED


async def test_openai_and_elevenlabs_tts_adapters_with_mock_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAI and ElevenLabs TTS adapters stream audio and classify errors cleanly."""
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "sk-tts-secret-123")
    monkeypatch.setenv(ELEVENLABS_API_KEY_ENV, "el-tts-secret-456")
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)
    cfg = load_voice_config()
    assert cfg.openai is not None and cfg.elevenlabs is not None

    seen_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def openai_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (str(request.url), dict(request.headers), json.loads(request.content.decode()))
        )
        return httpx.Response(
            200, headers={"content-type": "audio/mpeg"}, content=b"ID3openai-mp3"
        )

    openai_engine = OpenAITTSEngine(
        cfg.openai,
        http_client_factory=lambda timeout, verify: httpx.AsyncClient(
            transport=httpx.MockTransport(openai_handler), timeout=timeout
        ),
    )
    stream = await openai_engine.synthesize(
        SynthesisRequest(
            text="Hello from OpenAI.", model="gpt-4o-mini-tts", voice="coral", speed=1.2
        )
    )
    audio = b"".join([chunk async for chunk in stream.chunks])
    assert audio == b"ID3openai-mp3"
    assert seen_requests[0][0] == "https://api.openai.com/v1/audio/speech"
    assert seen_requests[0][1]["authorization"] == "Bearer sk-tts-secret-123"
    assert seen_requests[0][2]["voice"] == "coral"

    def el_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (str(request.url), dict(request.headers), json.loads(request.content.decode()))
        )
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"ID3el-mp3")

    el_engine = ElevenLabsTTSEngine(
        cfg.elevenlabs,
        http_client_factory=lambda timeout, verify: httpx.AsyncClient(
            transport=httpx.MockTransport(el_handler), timeout=timeout
        ),
    )
    el_stream = await el_engine.synthesize(
        SynthesisRequest(
            text="Hello from ElevenLabs.",
            model="eleven_flash_v2_5",
            voice="EXAVITQu4vr4xnSDxMaL",
            speed=1.0,
        )
    )
    el_audio = b"".join([chunk async for chunk in el_stream.chunks])
    assert el_audio == b"ID3el-mp3"
    assert (
        seen_requests[1][0]
        == "https://api.elevenlabs.io/v1/text-to-speech/EXAVITQu4vr4xnSDxMaL/stream"
    )
    assert seen_requests[1][1]["xi-api-key"] == "el-tts-secret-456"

    # Rate limit error is classified cleanly without leaking credentials.
    rate_limited_engine = OpenAITTSEngine(
        cfg.openai,
        http_client_factory=lambda timeout, verify: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    429,
                    json={
                        "error": {"code": "rate_limit_exceeded", "message": "sk-tts-secret-123"}
                    },
                )
            ),
            timeout=timeout,
        ),
    )
    with pytest.raises(
        voice.VoiceProviderError if hasattr(voice, "VoiceProviderError") else Exception
    ) as exc:
        await rate_limited_engine.synthesize(SynthesisRequest(text="Rate limited test."))
    assert getattr(exc.value, "code", None) == "rate_limited"
    assert "sk-tts-secret-123" not in str(exc.value)


def test_voice_settings_persistence_round_trip(tmp_path: Path) -> None:
    """GET/PUT /v1/settings/voice persists normalized non-secret user preferences."""
    from omnigent.db.db_models import ConversationBase
    from omnigent.db.utils import get_or_create_engine

    db_uri = f"sqlite:///{tmp_path / 'voice_settings.db'}"
    engine = get_or_create_engine(db_uri)
    ConversationBase.metadata.create_all(engine)
    store = UserSettingsStore(db_uri)

    app = FastAPI()
    app.include_router(
        create_voice_router(user_settings_store=store),
        prefix="/v1",
    )
    with TestClient(app) as tc:
        initial = tc.get("/v1/settings/voice")
        assert initial.status_code == 200
        assert initial.json()["stt_provider"] == "auto"
        assert initial.json()["tts_provider"] == "browser"
        assert initial.json()["cloud_opt_in"] is False

        saved = tc.put(
            "/v1/settings/voice",
            json={
                "profile": "custom",
                "stt_provider": "openai",
                "stt_model": "gpt-live-transcribe",
                "stt_language": "en-GB",
                "stt_keyterms": ["Omnigent", "Keel", "Omnigent"],
                "tts_provider": "elevenlabs",
                "tts_model": "eleven_flash_v2_5",
                "tts_voice": "EXAVITQu4vr4xnSDxMaL",
                "tts_speed": 1.15,
                "tts_sanitize_mode": "speech_safe",
                "cloud_opt_in": True,
            },
        )
        assert saved.status_code == 200
        data = saved.json()
        assert data["stt_provider"] == "openai"
        assert data["stt_keyterms"] == ["Omnigent", "Keel"]
        assert data["tts_provider"] == "elevenlabs"
        assert data["cloud_opt_in"] is True

        reloaded = tc.get("/v1/settings/voice")
        assert reloaded.status_code == 200
        assert reloaded.json() == data


def test_voice_provider_credential_write_only_lifecycle_and_admin_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Write-only credential endpoints save/remove keys immediately and gate non-admins."""
    from omnigent.errors import ErrorCode, OmnigentError

    monkeypatch.delenv(OPENAI_API_KEY_ENV, raising=False)
    monkeypatch.delenv(ELEVENLABS_API_KEY_ENV, raising=False)
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)

    # Admin / single-user can configure and remove keys without restart.
    admin_app = FastAPI()
    admin_app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("admin-user"),
            permission_store=_StubPermissionStore({"admin-user"}),  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    with TestClient(admin_app) as tc:
        before = tc.get("/v1/voice/capabilities").json()
        openai_before = next(
            p for p in before["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_before["available"] is False
        assert openai_before["credential_source"] == "none"
        assert openai_before["can_manage_credentials"] is True

        secret = "sk-live-write-only-test-key-987654321"
        saved_resp = tc.put(
            "/v1/voice/providers/openai/credential",
            json={"api_key": secret},
        )
        assert saved_resp.status_code == 200
        assert secret not in saved_resp.text
        openai_after = next(
            p for p in saved_resp.json()["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_after["available"] is True
        assert openai_after["credential_source"] == "keychain"

        # Invalid provider name fails closed.
        bad = tc.put(
            "/v1/voice/providers/unknown/credential",
            json={"api_key": secret},
        )
        assert bad.status_code == 400

        # Deleting removes the stored key immediately.
        deleted_resp = tc.delete("/v1/voice/providers/openai/credential")
        assert deleted_resp.status_code == 200
        openai_deleted = next(
            p for p in deleted_resp.json()["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_deleted["available"] is False
        assert openai_deleted["credential_source"] == "none"

    # Non-admin in multi-user deployment cannot manage server credentials.
    member_app = FastAPI()
    member_app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("regular-member"),
            permission_store=_StubPermissionStore({"admin-user"}),  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    with TestClient(member_app, raise_server_exceptions=True) as tc:
        caps = tc.get("/v1/voice/capabilities").json()
        openai_member = next(
            p for p in caps["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_member["can_manage_credentials"] is False
        with pytest.raises(OmnigentError) as exc:
            tc.put(
                "/v1/voice/providers/openai/credential",
                json={"api_key": "sk-blocked-member-key-123456"},
            )
        assert exc.value.code == ErrorCode.FORBIDDEN
