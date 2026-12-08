"""Provider-neutral voice configuration, capabilities, and speech-safe text helpers.

Implements the configuration, capability discovery, secret resolution, TLS
verification, and speech-safe text sanitization layers described in
``designs/provider-neutral-voice.md``.

Credentials stay strictly server-side (environment variables or ``keychain:``
references resolved via :func:`omnigent.onboarding.provider_config.resolve_secret`)
and are never serialized into capability responses, client settings, or logs.
"""

from __future__ import annotations

import logging
import os
import re
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import certifi

from omnigent.server.dictation import (
    ENGINE_FAKE,
    ENGINE_REMOTE,
    ENGINE_SHERPA,
    _selected_engine_name,
    engine_availability,
    get_engine_availability_by_name,
)

_logger = logging.getLogger(__name__)

# Built-in provider IDs.
PROVIDER_AUTO = "auto"
PROVIDER_BROWSER = "browser"
PROVIDER_SHERPA = ENGINE_SHERPA
PROVIDER_REMOTE = ENGINE_REMOTE
PROVIDER_OPENAI = "openai"
PROVIDER_OPENAI_LIVE = "openai-live"
PROVIDER_ELEVENLABS = "elevenlabs"
PROVIDER_CASCADED = "cascaded"
PROVIDER_FAKE = ENGINE_FAKE

# Stable machine-readable unavailability reasons (supplementing dictation.py).
REASON_VOICE_DISABLED = "voice_disabled"
REASON_CLOUD_DISABLED = "cloud_disabled"
REASON_PROVIDER_DISABLED = "provider_disabled"
REASON_API_KEY_MISSING = "api_key_missing"
REASON_UNSUPPORTED_PROVIDER = "unsupported_provider"

# Environment variables.
ALLOW_CLOUD_ENV = "OMNIGENT_VOICE_ALLOW_CLOUD"
OPENAI_API_KEY_ENV = "OPENAI_API_KEY"
OPENAI_VOICE_API_KEY_ENV = "OMNIGENT_VOICE_OPENAI_API_KEY"
OPENAI_BASE_URL_ENV = "OMNIGENT_VOICE_OPENAI_BASE_URL"
OPENAI_STT_MODEL_ENV = "OMNIGENT_VOICE_OPENAI_STT_MODEL"
OPENAI_TTS_MODEL_ENV = "OMNIGENT_VOICE_OPENAI_TTS_MODEL"
OPENAI_TTS_VOICE_ENV = "OMNIGENT_VOICE_OPENAI_TTS_VOICE"
OPENAI_LIVE_MODEL_ENV = "OMNIGENT_VOICE_OPENAI_LIVE_MODEL"

ELEVENLABS_API_KEY_ENV = "ELEVENLABS_API_KEY"
ELEVENLABS_VOICE_API_KEY_ENV = "OMNIGENT_VOICE_ELEVENLABS_API_KEY"
ELEVENLABS_BASE_URL_ENV = "OMNIGENT_VOICE_ELEVENLABS_BASE_URL"
ELEVENLABS_STT_MODEL_ENV = "OMNIGENT_VOICE_ELEVENLABS_STT_MODEL"
ELEVENLABS_TTS_MODEL_ENV = "OMNIGENT_VOICE_ELEVENLABS_TTS_MODEL"
ELEVENLABS_TTS_VOICE_ENV = "OMNIGENT_VOICE_ELEVENLABS_TTS_VOICE"

# Stable server-side secret names stored via omnigent.onboarding.secrets
# (OS keychain with 0600 secrets.json fallback). Never serialized to clients.
VOICE_SECRET_NAMES: dict[str, str] = {
    PROVIDER_OPENAI: "voice_openai_api_key",
    PROVIDER_ELEVENLABS: "voice_elevenlabs_api_key",
}

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com"
DEFAULT_ELEVENLABS_BASE_URL = "https://api.elevenlabs.io"

DEFAULT_OPENAI_STT_MODELS: tuple[str, ...] = (
    "gpt-live-transcribe",
    "gpt-4o-transcribe",
    "gpt-4o-mini-transcribe",
)
DEFAULT_OPENAI_TTS_MODELS: tuple[str, ...] = (
    "gpt-4o-mini-tts",
    "tts-1",
    "tts-1-hd",
)
DEFAULT_OPENAI_LIVE_MODELS: tuple[str, ...] = (
    "gpt-live-1.1",
    "gpt-realtime",
    "gpt-4o-realtime-preview",
)
DEFAULT_OPENAI_VOICES: tuple[tuple[str, str], ...] = (
    ("coral", "Coral"),
    ("alloy", "Alloy"),
    ("ash", "Ash"),
    ("ballad", "Ballad"),
    ("echo", "Echo"),
    ("fable", "Fable"),
    ("nova", "Nova"),
    ("onyx", "Onyx"),
    ("sage", "Sage"),
    ("shimmer", "Shimmer"),
    ("verse", "Verse"),
)

DEFAULT_ELEVENLABS_STT_MODELS: tuple[str, ...] = (
    "scribe_v3_live",
    "scribe_v2_realtime",
)
DEFAULT_ELEVENLABS_TTS_MODELS: tuple[str, ...] = (
    "eleven_flash_v2_5",
    "eleven_v4_turbo",
    "eleven_turbo_v2_5",
    "eleven_multilingual_v2",
)
# Curated ElevenLabs built-in voice IDs paired with human labels.
DEFAULT_ELEVENLABS_VOICES: tuple[tuple[str, str], ...] = (
    ("EXAVITQu4vr4xnSDxMaL", "Sarah"),
    ("21m00Tcm4TlvDq8ikWAM", "Rachel"),
    ("JBFqnCBsd6RMkjVDRZzb", "George"),
    ("N2lVS1w4EtoT3dr4eOWO", "Callum"),
    ("pNInz6obpgDQGcFmaJgB", "Adam"),
    ("Xb7hH8MSUJpSbSDYk0k2", "Alice"),
)

DEFAULT_VOICE_PROFILE = "local"

MAX_KEYTERMS = 50
MAX_KEYTERM_CHARS = 64
MAX_LANGUAGE_CHARS = 24
MAX_TTS_INPUT_CHARS = 12_000
MAX_TTS_SPEECH_CHARS = 4_096
MIN_TTS_SPEED = 0.5
MAX_TTS_SPEED = 2.0
DEFAULT_TTS_SPEED = 1.0
DEFAULT_SANITIZE_MODE = "speech_safe"
VALID_SANITIZE_MODES = frozenset({"speech_safe", "plain"})
VALID_TURN_DETECTION_MODES = frozenset({"server_vad", "manual"})
VALID_CONVERSATION_MODES = frozenset({"cascaded", "live"})
VALID_CONVERSATION_TURN_MODES = frozenset({"manual", "silence"})

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
_SAFE_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Speech-safe text sanitization patterns.
_FENCED_CODE_RE = re.compile(
    r"(^|\n)[ \t]*(?:```|~~~)[^\n]*\n[\s\S]*?(?:\n[ \t]*(?:```|~~~)[ \t]*(?=\n|$)|$)"
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+PRIVATE KEY-----",
    re.IGNORECASE,
)
_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"
    r"|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{12,}\b"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    r"|(?i:\bBearer\s+[A-Za-z0-9._~+/=-]{16,})"
    r")"
)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BARE_URL_RE = re.compile(r"https?://[^\s<>()\"']+")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_PREFIX_RE = re.compile(r"(^|\n)[ \t]*#{1,6}[ \t]+")
_BLOCKQUOTE_PREFIX_RE = re.compile(r"(^|\n)[ \t]*>[ \t]?")
_LIST_BULLET_RE = re.compile(r"(^|\n)[ \t]*[-*+][ \t]+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
_EMPHASIS_RE = re.compile(r"(\*\*|__|\*|~~)")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return default


def is_loopback_url(url: str) -> bool:
    """Return True when *url* targets a loopback host (127.0.0.1, localhost, ::1)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def validate_provider_url(url: str, *, allow_ws: bool = False) -> str:
    """Validate an operator-configured provider base URL.

    Non-loopback endpoints must use TLS (``https://`` or ``wss://``) so
    credentials and audio never traverse the network in plaintext.
    """
    cleaned = url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    allowed_schemes = {"https", "http"}
    if allow_ws:
        allowed_schemes.update({"wss", "ws"})
    if parsed.scheme not in allowed_schemes or not parsed.netloc:
        raise ValueError(f"invalid provider base URL: {url!r}")
    if parsed.scheme in {"http", "ws"} and not is_loopback_url(cleaned):
        raise ValueError("non-loopback voice provider URLs must use TLS (https:// or wss://)")
    return cleaned


def to_websocket_base_url(base_url: str) -> str:
    """Convert an ``http(s)://`` or ``ws(s)://`` base URL into its WebSocket scheme."""
    validated = validate_provider_url(base_url, allow_ws=True)
    if validated.startswith("https://"):
        return "wss://" + validated[len("https://") :]
    if validated.startswith("http://"):
        return "ws://" + validated[len("http://") :]
    return validated


def build_tls_ssl_context(url: str) -> ssl.SSLContext | None:
    """Return a verified TLS context for ``https://``/``wss://`` URLs, else ``None``."""
    parsed = urlparse(url)
    if parsed.scheme in {"https", "wss"}:
        return ssl.create_default_context(cafile=certifi.where())
    if not is_loopback_url(url):
        raise ValueError("refusing unencrypted non-loopback voice connection")
    return None


def _load_stored_voice_secret(secret_name: str | None) -> str | None:
    """Read a voice credential from Omnigent's server secret store (keychain / 0600 file)."""
    if not secret_name:
        return None
    try:
        from omnigent.onboarding import secrets

        stored = secrets.load_secret(secret_name)
        return stored.strip() if isinstance(stored, str) and stored.strip() else None
    except Exception:  # noqa: BLE001 - inaccessible keyring falls back cleanly to env/unconfigured
        return None


def store_voice_credential(provider_id: str, api_key: str) -> None:
    """Persist a provider API key in Omnigent's server-side secret store (write-only)."""
    secret_name = VOICE_SECRET_NAMES.get(provider_id)
    if secret_name is None:
        raise ValueError(f"Unsupported voice credential provider: {provider_id!r}")
    cleaned = api_key.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("API key must not be empty or contain whitespace")
    from omnigent.onboarding import secrets

    secrets.store_secret(secret_name, cleaned)


def delete_voice_credential(provider_id: str) -> None:
    """Remove a stored provider API key from Omnigent's server-side secret store."""
    secret_name = VOICE_SECRET_NAMES.get(provider_id)
    if secret_name is None:
        raise ValueError(f"Unsupported voice credential provider: {provider_id!r}")
    from omnigent.onboarding import secrets

    secrets.delete_secret(secret_name)


def _resolve_secret_with_source(
    *,
    api_key_ref: str | None,
    secret_name: str | None,
    env_vars: tuple[str, ...],
) -> tuple[str | None, str]:
    """Resolve a provider API key and its non-secret source label."""
    if api_key_ref:
        try:
            from omnigent.onboarding.provider_config import resolve_secret

            value = resolve_secret(api_key_ref).strip()
            if value:
                return value, "config"
        except Exception:  # noqa: BLE001 - missing secret reports unavailable, not crash
            pass
    stored = _load_stored_voice_secret(secret_name)
    if stored:
        return stored, "keychain"
    for var in env_vars:
        raw = os.environ.get(var, "").strip()
        if raw:
            return raw, "env"
    return None, "none"


@dataclass(frozen=True)
class VoiceOption:
    """Selectable TTS voice identifier and display label."""

    id: str
    label: str

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "label": self.label}


@dataclass(frozen=True)
class CloudProviderConfig:
    """Server-side configuration for one cloud voice provider."""

    provider_id: str
    enabled: bool
    api_key_ref: str | None
    env_vars: tuple[str, ...]
    base_url: str
    stt_models: tuple[str, ...]
    default_stt_model: str
    tts_models: tuple[str, ...]
    default_tts_model: str
    voices: tuple[VoiceOption, ...]
    default_voice: str
    live_models: tuple[str, ...] = ()
    default_live_model: str | None = None
    timeout_s: float = 15.0

    @property
    def secret_name(self) -> str | None:
        return VOICE_SECRET_NAMES.get(self.provider_id)

    def resolve_api_key(self) -> str | None:
        value, _ = _resolve_secret_with_source(
            api_key_ref=self.api_key_ref,
            secret_name=self.secret_name,
            env_vars=self.env_vars,
        )
        return value

    def credential_source(self) -> str:
        _, source = _resolve_secret_with_source(
            api_key_ref=self.api_key_ref,
            secret_name=self.secret_name,
            env_vars=self.env_vars,
        )
        return source

    def availability(self, *, voice_enabled: bool, allow_cloud: bool) -> tuple[bool, str | None]:
        if not voice_enabled:
            return False, REASON_VOICE_DISABLED
        if not allow_cloud:
            return False, REASON_CLOUD_DISABLED
        if not self.enabled:
            return False, REASON_PROVIDER_DISABLED
        if not self.resolve_api_key():
            return False, REASON_API_KEY_MISSING
        return True, None


@dataclass(frozen=True)
class VoiceRoleSpec:
    """Provider settings for one role (transcription or synthesis) inside a profile."""

    provider: str
    model: str | None = None
    voice: str | None = None
    language: str | None = None
    keyterms: tuple[str, ...] = ()
    speed: float | None = None
    turn_detection: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"provider": self.provider}
        if self.model is not None:
            payload["model"] = self.model
        if self.voice is not None:
            payload["voice"] = self.voice
        if self.language is not None:
            payload["language"] = self.language
        if self.keyterms:
            payload["keyterms"] = list(self.keyterms)
        if self.speed is not None:
            payload["speed"] = self.speed
        if self.turn_detection is not None:
            payload["turn_detection"] = self.turn_detection
        return payload


@dataclass(frozen=True)
class VoiceProfileSpec:
    """Named server-authorized voice profile combining independent roles."""

    id: str
    label: str
    transcription: VoiceRoleSpec | None = None
    synthesis: VoiceRoleSpec | None = None
    conversation: VoiceRoleSpec | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "transcription": self.transcription.to_dict() if self.transcription else None,
            "synthesis": self.synthesis.to_dict() if self.synthesis else None,
            "conversation": self.conversation.to_dict() if self.conversation else None,
        }


@dataclass(frozen=True)
class VoiceServerConfig:
    """Resolved server-side voice configuration (non-secret settings + secret refs)."""

    enabled: bool = True
    allow_cloud: bool = True
    default_profile: str = DEFAULT_VOICE_PROFILE
    profiles: dict[str, VoiceProfileSpec] = field(default_factory=dict)
    openai: CloudProviderConfig | None = None
    elevenlabs: CloudProviderConfig | None = None


def _coerce_str_tuple(raw: Any, fallback: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return fallback
    items = tuple(
        dict.fromkeys(str(item).strip() for item in raw if isinstance(item, str) and item.strip())
    )
    return items or fallback


def _coerce_voices(raw: Any, fallback: tuple[tuple[str, str], ...]) -> tuple[VoiceOption, ...]:
    if isinstance(raw, list):
        parsed: list[VoiceOption] = []
        seen: set[str] = set()
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                vid = entry.strip()
                if vid not in seen and _SAFE_VOICE_ID_RE.match(vid):
                    seen.add(vid)
                    parsed.append(VoiceOption(id=vid, label=vid))
            elif isinstance(entry, Mapping):
                vid = str(entry.get("id", "")).strip()
                label = str(entry.get("label", "")).strip() or vid
                if vid and vid not in seen and _SAFE_VOICE_ID_RE.match(vid):
                    seen.add(vid)
                    parsed.append(VoiceOption(id=vid, label=label))
        if parsed:
            return tuple(parsed)
    return tuple(VoiceOption(id=vid, label=label) for vid, label in fallback)


def _parse_role(raw: Any) -> VoiceRoleSpec | None:
    if not isinstance(raw, Mapping):
        return None
    provider = str(raw.get("provider", "")).strip().lower()
    if not provider:
        return None
    model = (
        str(raw["model"]).strip()
        if isinstance(raw.get("model"), str) and raw["model"].strip()
        else None
    )
    voice = (
        str(raw["voice"]).strip()
        if isinstance(raw.get("voice"), str) and raw["voice"].strip()
        else None
    )
    language = (
        str(raw["language"]).strip()
        if isinstance(raw.get("language"), str) and raw["language"].strip()
        else None
    )
    keyterms = normalize_keyterms(raw.get("keyterms"))
    speed_raw = raw.get("speed")
    speed: float | None = None
    if isinstance(speed_raw, (int, float)) and not isinstance(speed_raw, bool):
        speed = max(MIN_TTS_SPEED, min(MAX_TTS_SPEED, float(speed_raw)))
    turn_raw = raw.get("turn_detection")
    turn_detection = (
        turn_raw.strip().lower()
        if isinstance(turn_raw, str) and turn_raw.strip().lower() in VALID_TURN_DETECTION_MODES
        else None
    )
    return VoiceRoleSpec(
        provider=provider,
        model=model,
        voice=voice,
        language=language,
        keyterms=keyterms,
        speed=speed,
        turn_detection=turn_detection,
    )


def _parse_cloud_provider(
    provider_id: str,
    raw: Mapping[str, Any] | None,
    *,
    env_vars: tuple[str, ...],
    base_url_env: str,
    default_base_url: str,
    stt_model_env: str,
    default_stt_models: tuple[str, ...],
    tts_model_env: str,
    default_tts_models: tuple[str, ...],
    tts_voice_env: str,
    default_voices: tuple[tuple[str, str], ...],
    live_model_env: str | None = None,
    default_live_models: tuple[str, ...] = (),
) -> CloudProviderConfig:
    cfg = raw if isinstance(raw, Mapping) else {}
    enabled = cfg.get("enabled", True) is not False
    api_key_ref_raw = cfg.get("api_key_ref")
    api_key_ref = (
        api_key_ref_raw.strip()
        if isinstance(api_key_ref_raw, str) and api_key_ref_raw.strip()
        else None
    )
    base_url_raw = os.environ.get(base_url_env, "").strip() or (
        str(cfg.get("base_url", "")).strip() if isinstance(cfg.get("base_url"), str) else ""
    )
    base_url = default_base_url
    if base_url_raw:
        try:
            base_url = validate_provider_url(base_url_raw, allow_ws=True)
        except ValueError as exc:
            _logger.warning("ignoring invalid %s base_url: %s", provider_id, exc)

    stt_models = _coerce_str_tuple(cfg.get("stt_models"), default_stt_models)
    default_stt_model = (
        os.environ.get(stt_model_env, "").strip()
        or (
            str(cfg.get("default_stt_model", "")).strip()
            if isinstance(cfg.get("default_stt_model"), str)
            else ""
        )
        or stt_models[0]
    )
    if default_stt_model not in stt_models:
        stt_models = (default_stt_model, *stt_models)

    tts_models = _coerce_str_tuple(cfg.get("tts_models"), default_tts_models)
    default_tts_model = (
        os.environ.get(tts_model_env, "").strip()
        or (
            str(cfg.get("default_tts_model", "")).strip()
            if isinstance(cfg.get("default_tts_model"), str)
            else ""
        )
        or tts_models[0]
    )
    if default_tts_model not in tts_models:
        tts_models = (default_tts_model, *tts_models)

    voices = _coerce_voices(cfg.get("voices"), default_voices)
    default_voice = (
        os.environ.get(tts_voice_env, "").strip()
        or (
            str(cfg.get("default_voice", "")).strip()
            if isinstance(cfg.get("default_voice"), str)
            else ""
        )
        or voices[0].id
    )
    if default_voice not in {v.id for v in voices} and _SAFE_VOICE_ID_RE.match(default_voice):
        voices = (VoiceOption(id=default_voice, label=default_voice), *voices)

    live_models = _coerce_str_tuple(cfg.get("live_models"), default_live_models)
    default_live_model: str | None = None
    if live_models or live_model_env:
        env_live = os.environ.get(live_model_env, "").strip() if live_model_env else ""
        cfg_live = (
            str(cfg.get("default_live_model", "")).strip()
            if isinstance(cfg.get("default_live_model"), str)
            else ""
        )
        default_live_model = env_live or cfg_live or (live_models[0] if live_models else None)
        if default_live_model and default_live_model not in live_models:
            live_models = (default_live_model, *live_models)

    timeout_raw = cfg.get("timeout_s", 15.0)
    timeout_s = (
        float(timeout_raw)
        if isinstance(timeout_raw, (int, float))
        and not isinstance(timeout_raw, bool)
        and timeout_raw > 0
        else 15.0
    )

    return CloudProviderConfig(
        provider_id=provider_id,
        enabled=enabled,
        api_key_ref=api_key_ref,
        env_vars=env_vars,
        base_url=base_url,
        stt_models=stt_models,
        default_stt_model=default_stt_model,
        tts_models=tts_models,
        default_tts_model=default_tts_model,
        voices=voices,
        default_voice=default_voice,
        live_models=live_models,
        default_live_model=default_live_model,
        timeout_s=min(timeout_s, 60.0),
    )


def load_voice_config(server_config: Mapping[str, Any] | None = None) -> VoiceServerConfig:
    """Resolve the server's voice configuration from YAML config and env vars."""
    raw_voice = server_config.get("voice") if isinstance(server_config, Mapping) else None
    voice_cfg = raw_voice if isinstance(raw_voice, Mapping) else {}
    enabled = voice_cfg.get("enabled", True) is not False
    allow_cloud_cfg = voice_cfg.get("allow_cloud", True) is not False
    allow_cloud = allow_cloud_cfg and _env_bool(ALLOW_CLOUD_ENV, True)

    providers_cfg = (
        voice_cfg.get("providers") if isinstance(voice_cfg.get("providers"), Mapping) else {}
    )

    openai_cfg = _parse_cloud_provider(
        PROVIDER_OPENAI,
        providers_cfg.get(PROVIDER_OPENAI),
        env_vars=(OPENAI_VOICE_API_KEY_ENV, OPENAI_API_KEY_ENV),
        base_url_env=OPENAI_BASE_URL_ENV,
        default_base_url=DEFAULT_OPENAI_BASE_URL,
        stt_model_env=OPENAI_STT_MODEL_ENV,
        default_stt_models=DEFAULT_OPENAI_STT_MODELS,
        tts_model_env=OPENAI_TTS_MODEL_ENV,
        default_tts_models=DEFAULT_OPENAI_TTS_MODELS,
        tts_voice_env=OPENAI_TTS_VOICE_ENV,
        default_voices=DEFAULT_OPENAI_VOICES,
        live_model_env=OPENAI_LIVE_MODEL_ENV,
        default_live_models=DEFAULT_OPENAI_LIVE_MODELS,
    )
    elevenlabs_cfg = _parse_cloud_provider(
        PROVIDER_ELEVENLABS,
        providers_cfg.get(PROVIDER_ELEVENLABS),
        env_vars=(ELEVENLABS_VOICE_API_KEY_ENV, ELEVENLABS_API_KEY_ENV),
        base_url_env=ELEVENLABS_BASE_URL_ENV,
        default_base_url=DEFAULT_ELEVENLABS_BASE_URL,
        stt_model_env=ELEVENLABS_STT_MODEL_ENV,
        default_stt_models=DEFAULT_ELEVENLABS_STT_MODELS,
        tts_model_env=ELEVENLABS_TTS_MODEL_ENV,
        default_tts_models=DEFAULT_ELEVENLABS_TTS_MODELS,
        tts_voice_env=ELEVENLABS_TTS_VOICE_ENV,
        default_voices=DEFAULT_ELEVENLABS_VOICES,
    )

    profiles: dict[str, VoiceProfileSpec] = {}
    raw_profiles = voice_cfg.get("profiles")
    if isinstance(raw_profiles, Mapping):
        for profile_id, raw_profile in raw_profiles.items():
            pid = str(profile_id).strip()
            if not pid or not _SAFE_ID_RE.match(pid) or not isinstance(raw_profile, Mapping):
                continue
            label = (
                str(raw_profile.get("label", "")).strip()
                if isinstance(raw_profile.get("label"), str)
                else ""
            ) or pid.replace("-", " ").replace("_", " ").title()
            profiles[pid] = VoiceProfileSpec(
                id=pid,
                label=label,
                transcription=_parse_role(raw_profile.get("transcription")),
                synthesis=_parse_role(raw_profile.get("synthesis")),
                conversation=_parse_role(raw_profile.get("conversation")),
            )

    if DEFAULT_VOICE_PROFILE not in profiles:
        profiles[DEFAULT_VOICE_PROFILE] = VoiceProfileSpec(
            id=DEFAULT_VOICE_PROFILE,
            label="Local / Browser (Default)",
            transcription=VoiceRoleSpec(provider=PROVIDER_AUTO),
            synthesis=VoiceRoleSpec(provider=PROVIDER_BROWSER),
        )

    default_profile_raw = voice_cfg.get("default_profile")
    default_profile = (
        default_profile_raw.strip()
        if isinstance(default_profile_raw, str) and default_profile_raw.strip() in profiles
        else DEFAULT_VOICE_PROFILE
    )

    return VoiceServerConfig(
        enabled=enabled,
        allow_cloud=allow_cloud,
        default_profile=default_profile,
        profiles=profiles,
        openai=openai_cfg,
        elevenlabs=elevenlabs_cfg,
    )


def voice_capabilities(
    server_config: Mapping[str, Any] | None = None,
    *,
    can_manage_credentials: bool = False,
) -> dict[str, Any]:
    """Return a sanitized capability document safe to expose to clients.

    Never includes credentials, secret references, or internal URLs.
    """
    cfg = load_voice_config(server_config)
    selected_engine = _selected_engine_name()
    sherpa_ok, sherpa_reason = get_engine_availability_by_name(ENGINE_SHERPA)
    remote_ok, remote_reason = get_engine_availability_by_name(ENGINE_REMOTE)
    openai_ok, openai_reason = (
        cfg.openai.availability(voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud)
        if cfg.openai
        else (False, REASON_PROVIDER_DISABLED)
    )
    elevenlabs_ok, elevenlabs_reason = (
        cfg.elevenlabs.availability(voice_enabled=cfg.enabled, allow_cloud=cfg.allow_cloud)
        if cfg.elevenlabs
        else (False, REASON_PROVIDER_DISABLED)
    )
    openai_cred_source = cfg.openai.credential_source() if cfg.openai else "none"
    elevenlabs_cred_source = cfg.elevenlabs.credential_source() if cfg.elevenlabs else "none"
    manage_allowed = can_manage_credentials and cfg.enabled and cfg.allow_cloud

    transcription_providers: list[dict[str, Any]] = [
        {
            "id": PROVIDER_BROWSER,
            "label": "Browser Web Speech",
            "roles": ["transcription"],
            "available": cfg.enabled,
            "unavailable_reason": None if cfg.enabled else REASON_VOICE_DISABLED,
            "external_data": False,
            "data_destination": "Browser speech service",
            "streaming": True,
            "models": [],
            "default_model": None,
            "voices": [],
            "default_voice": None,
            "supports_language": True,
            "supports_keyterms": False,
            "supports_speed": False,
        },
        {
            "id": PROVIDER_SHERPA,
            "label": "Local Server (Sherpa)",
            "roles": ["transcription"],
            "available": cfg.enabled and sherpa_ok,
            "unavailable_reason": (REASON_VOICE_DISABLED if not cfg.enabled else sherpa_reason),
            "external_data": False,
            "data_destination": "Local Omnigent server",
            "streaming": True,
            "models": [],
            "default_model": None,
            "voices": [],
            "default_voice": None,
            "supports_language": False,
            "supports_keyterms": False,
            "supports_speed": False,
        },
        {
            "id": PROVIDER_OPENAI,
            "label": "OpenAI Realtime Transcription",
            "roles": ["transcription"],
            "available": openai_ok,
            "unavailable_reason": openai_reason,
            "external_data": True,
            "data_destination": "OpenAI API",
            "streaming": True,
            "models": list(cfg.openai.stt_models) if cfg.openai else [],
            "default_model": cfg.openai.default_stt_model if cfg.openai else None,
            "voices": [],
            "default_voice": None,
            "supports_language": True,
            "supports_keyterms": True,
            "supports_speed": False,
            "credential_source": openai_cred_source,
            "can_manage_credentials": manage_allowed,
        },
        {
            "id": PROVIDER_ELEVENLABS,
            "label": "ElevenLabs Scribe Realtime",
            "roles": ["transcription"],
            "available": elevenlabs_ok,
            "unavailable_reason": elevenlabs_reason,
            "external_data": True,
            "data_destination": "ElevenLabs API",
            "streaming": True,
            "models": list(cfg.elevenlabs.stt_models) if cfg.elevenlabs else [],
            "default_model": cfg.elevenlabs.default_stt_model if cfg.elevenlabs else None,
            "voices": [],
            "default_voice": None,
            "supports_language": True,
            "supports_keyterms": True,
            "supports_speed": False,
            "credential_source": elevenlabs_cred_source,
            "can_manage_credentials": manage_allowed,
        },
    ]

    if remote_ok or selected_engine == ENGINE_REMOTE:
        transcription_providers.append(
            {
                "id": PROVIDER_REMOTE,
                "label": "Remote Dictation Worker",
                "roles": ["transcription"],
                "available": cfg.enabled and remote_ok,
                "unavailable_reason": (
                    REASON_VOICE_DISABLED if not cfg.enabled else remote_reason
                ),
                "external_data": False,
                "data_destination": "Operator dictation worker",
                "streaming": True,
                "models": [],
                "default_model": None,
                "voices": [],
                "default_voice": None,
                "supports_language": False,
                "supports_keyterms": False,
                "supports_speed": False,
            }
        )

    if selected_engine == ENGINE_FAKE:
        transcription_providers.append(
            {
                "id": PROVIDER_FAKE,
                "label": "Fake Dictation (Test)",
                "roles": ["transcription"],
                "available": cfg.enabled,
                "unavailable_reason": None if cfg.enabled else REASON_VOICE_DISABLED,
                "external_data": False,
                "data_destination": "Local test harness",
                "streaming": True,
                "models": [],
                "default_model": None,
                "voices": [],
                "default_voice": None,
                "supports_language": False,
                "supports_keyterms": False,
                "supports_speed": False,
            }
        )

    synthesis_providers: list[dict[str, Any]] = [
        {
            "id": PROVIDER_BROWSER,
            "label": "Browser Speech Synthesis",
            "roles": ["synthesis"],
            "available": cfg.enabled,
            "unavailable_reason": None if cfg.enabled else REASON_VOICE_DISABLED,
            "external_data": False,
            "data_destination": "Local browser",
            "streaming": False,
            "models": [],
            "default_model": None,
            "voices": [],
            "default_voice": None,
            "supports_language": True,
            "supports_keyterms": False,
            "supports_speed": True,
        },
        {
            "id": PROVIDER_OPENAI,
            "label": "OpenAI Text-to-Speech",
            "roles": ["synthesis"],
            "available": openai_ok,
            "unavailable_reason": openai_reason,
            "external_data": True,
            "data_destination": "OpenAI API",
            "streaming": True,
            "models": list(cfg.openai.tts_models) if cfg.openai else [],
            "default_model": cfg.openai.default_tts_model if cfg.openai else None,
            "voices": [v.to_dict() for v in cfg.openai.voices] if cfg.openai else [],
            "default_voice": cfg.openai.default_voice if cfg.openai else None,
            "supports_language": False,
            "supports_keyterms": False,
            "supports_speed": True,
            "credential_source": openai_cred_source,
            "can_manage_credentials": manage_allowed,
        },
        {
            "id": PROVIDER_ELEVENLABS,
            "label": "ElevenLabs Streaming TTS",
            "roles": ["synthesis"],
            "available": elevenlabs_ok,
            "unavailable_reason": elevenlabs_reason,
            "external_data": True,
            "data_destination": "ElevenLabs API",
            "streaming": True,
            "models": list(cfg.elevenlabs.tts_models) if cfg.elevenlabs else [],
            "default_model": cfg.elevenlabs.default_tts_model if cfg.elevenlabs else None,
            "voices": [v.to_dict() for v in cfg.elevenlabs.voices] if cfg.elevenlabs else [],
            "default_voice": cfg.elevenlabs.default_voice if cfg.elevenlabs else None,
            "supports_language": False,
            "supports_keyterms": False,
            "supports_speed": True,
            "credential_source": elevenlabs_cred_source,
            "can_manage_credentials": manage_allowed,
        },
    ]

    conversation_providers: list[dict[str, Any]] = [
        {
            "id": PROVIDER_CASCADED,
            "label": "Turn-based (STT → Agent → TTS)",
            "roles": ["conversation"],
            "available": cfg.enabled,
            "unavailable_reason": None if cfg.enabled else REASON_VOICE_DISABLED,
            "external_data": False,
            "data_destination": "Uses selected dictation & read-aloud providers",
            "streaming": True,
            "models": [],
            "default_model": None,
            "voices": [],
            "default_voice": None,
            "supports_language": True,
            "supports_keyterms": True,
            "supports_speed": True,
            "transport": "cascaded",
            "turn_modes": ["manual", "silence"],
            "supports_barge_in": False,
            "supports_delegation": False,
        },
        {
            "id": PROVIDER_OPENAI_LIVE,
            "label": "OpenAI GPT-Live (WebRTC + Sideband)",
            "roles": ["conversation"],
            "available": openai_ok,
            "unavailable_reason": openai_reason,
            "external_data": True,
            "data_destination": "OpenAI Realtime WebRTC + server sideband",
            "streaming": True,
            "models": list(cfg.openai.live_models) if cfg.openai else [],
            "default_model": cfg.openai.default_live_model if cfg.openai else None,
            "voices": [v.to_dict() for v in cfg.openai.voices] if cfg.openai else [],
            "default_voice": cfg.openai.default_voice if cfg.openai else None,
            "supports_language": False,
            "supports_keyterms": False,
            "supports_speed": False,
            "transport": "webrtc_sideband",
            "turn_modes": ["full_duplex"],
            "supports_barge_in": True,
            "supports_delegation": True,
            "credential_source": openai_cred_source,
            "can_manage_credentials": manage_allowed,
        },
    ]

    default_dictation_available, _ = engine_availability()
    return {
        "enabled": cfg.enabled,
        "allow_cloud": cfg.allow_cloud,
        "default_profile": cfg.default_profile,
        "default_dictation_engine": selected_engine,
        "default_dictation_available": default_dictation_available,
        "profiles": [profile.to_dict() for profile in cfg.profiles.values()],
        "transcription_providers": transcription_providers,
        "synthesis_providers": synthesis_providers,
        "conversation_providers": conversation_providers,
    }


def normalize_keyterms(raw: Any) -> tuple[str, ...]:
    """Normalize allowlisted technical vocabulary hints (bounded count and length)."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        candidates = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        candidates = [str(item).strip() for item in raw if isinstance(item, str)]
    else:
        return ()
    cleaned: list[str] = []
    seen: set[str] = set()
    for term in candidates:
        if not term or len(term) > MAX_KEYTERM_CHARS:
            continue
        # Strip control chars / newlines so hints stay single-line vocabulary tokens.
        normalized = re.sub(r"[\r\n\t]+", " ", term).strip()
        if not normalized or normalized.lower() in seen:
            continue
        seen.add(normalized.lower())
        cleaned.append(normalized)
        if len(cleaned) >= MAX_KEYTERMS:
            break
    return tuple(cleaned)


def normalize_language(raw: Any) -> str | None:
    """Validate an optional BCP-47 / ISO-639 language tag (e.g. ``en``, ``en-GB``)."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > MAX_LANGUAGE_CHARS:
        return None
    if not _SAFE_LANGUAGE_RE.match(cleaned):
        return None
    return cleaned


def default_voice_settings() -> dict[str, Any]:
    """Default non-secret user voice preferences (local/browser, cloud opt-in off)."""
    return {
        "profile": DEFAULT_VOICE_PROFILE,
        "stt_provider": PROVIDER_AUTO,
        "stt_model": None,
        "stt_language": None,
        "stt_keyterms": [],
        "tts_provider": PROVIDER_BROWSER,
        "tts_model": None,
        "tts_voice": None,
        "tts_speed": DEFAULT_TTS_SPEED,
        "tts_sanitize_mode": DEFAULT_SANITIZE_MODE,
        "conversation_mode": "cascaded",
        "conversation_provider": PROVIDER_CASCADED,
        "conversation_model": None,
        "conversation_voice": None,
        "conversation_turn_mode": "manual",
        "conversation_confirm_dispatch": True,
        "cloud_opt_in": False,
    }


def normalize_voice_settings(raw: Any) -> dict[str, Any]:
    """Validate and normalize a persisted or submitted user voice settings object."""
    defaults = default_voice_settings()
    if not isinstance(raw, Mapping):
        return defaults

    profile_raw = raw.get("profile")
    profile = (
        profile_raw.strip()
        if isinstance(profile_raw, str)
        and profile_raw.strip()
        and _SAFE_ID_RE.match(profile_raw.strip())
        else defaults["profile"]
    )

    valid_stt = {
        PROVIDER_AUTO,
        PROVIDER_BROWSER,
        PROVIDER_SHERPA,
        PROVIDER_REMOTE,
        PROVIDER_OPENAI,
        PROVIDER_ELEVENLABS,
        PROVIDER_FAKE,
    }
    stt_provider_raw = raw.get("stt_provider")
    stt_provider = (
        stt_provider_raw.strip().lower()
        if isinstance(stt_provider_raw, str) and stt_provider_raw.strip().lower() in valid_stt
        else defaults["stt_provider"]
    )

    stt_model_raw = raw.get("stt_model")
    stt_model = (
        stt_model_raw.strip()
        if isinstance(stt_model_raw, str)
        and stt_model_raw.strip()
        and _SAFE_ID_RE.match(stt_model_raw.strip())
        else None
    )

    stt_language = normalize_language(raw.get("stt_language"))
    stt_keyterms = list(normalize_keyterms(raw.get("stt_keyterms")))

    valid_tts = {
        PROVIDER_BROWSER,
        PROVIDER_OPENAI,
        PROVIDER_ELEVENLABS,
        PROVIDER_FAKE,
    }
    tts_provider_raw = raw.get("tts_provider")
    tts_provider = (
        tts_provider_raw.strip().lower()
        if isinstance(tts_provider_raw, str) and tts_provider_raw.strip().lower() in valid_tts
        else defaults["tts_provider"]
    )

    tts_model_raw = raw.get("tts_model")
    tts_model = (
        tts_model_raw.strip()
        if isinstance(tts_model_raw, str)
        and tts_model_raw.strip()
        and _SAFE_ID_RE.match(tts_model_raw.strip())
        else None
    )

    tts_voice_raw = raw.get("tts_voice")
    tts_voice = (
        tts_voice_raw.strip()
        if isinstance(tts_voice_raw, str)
        and tts_voice_raw.strip()
        and _SAFE_VOICE_ID_RE.match(tts_voice_raw.strip())
        else None
    )

    speed_raw = raw.get("tts_speed", DEFAULT_TTS_SPEED)
    if isinstance(speed_raw, (int, float)) and not isinstance(speed_raw, bool):
        tts_speed = round(max(MIN_TTS_SPEED, min(MAX_TTS_SPEED, float(speed_raw))), 2)
    else:
        tts_speed = DEFAULT_TTS_SPEED

    sanitize_raw = raw.get("tts_sanitize_mode", DEFAULT_SANITIZE_MODE)
    tts_sanitize_mode = (
        sanitize_raw.strip().lower()
        if isinstance(sanitize_raw, str) and sanitize_raw.strip().lower() in VALID_SANITIZE_MODES
        else DEFAULT_SANITIZE_MODE
    )

    cloud_opt_in = raw.get("cloud_opt_in") is True

    conv_mode_raw = raw.get("conversation_mode", "cascaded")
    conversation_mode = (
        conv_mode_raw.strip().lower()
        if isinstance(conv_mode_raw, str)
        and conv_mode_raw.strip().lower() in VALID_CONVERSATION_MODES
        else "cascaded"
    )

    valid_conv_providers = {PROVIDER_CASCADED, PROVIDER_OPENAI_LIVE}
    conv_provider_raw = raw.get("conversation_provider", PROVIDER_CASCADED)
    conversation_provider = (
        conv_provider_raw.strip().lower()
        if isinstance(conv_provider_raw, str)
        and conv_provider_raw.strip().lower() in valid_conv_providers
        else PROVIDER_CASCADED
    )

    conv_model_raw = raw.get("conversation_model")
    conversation_model = (
        conv_model_raw.strip()
        if isinstance(conv_model_raw, str)
        and conv_model_raw.strip()
        and _SAFE_ID_RE.match(conv_model_raw.strip())
        else None
    )

    conv_voice_raw = raw.get("conversation_voice")
    conversation_voice = (
        conv_voice_raw.strip()
        if isinstance(conv_voice_raw, str)
        and conv_voice_raw.strip()
        and _SAFE_VOICE_ID_RE.match(conv_voice_raw.strip())
        else None
    )

    conv_turn_raw = raw.get("conversation_turn_mode", "manual")
    conversation_turn_mode = (
        conv_turn_raw.strip().lower()
        if isinstance(conv_turn_raw, str)
        and conv_turn_raw.strip().lower() in VALID_CONVERSATION_TURN_MODES
        else "manual"
    )

    conversation_confirm_dispatch = raw.get("conversation_confirm_dispatch") is not False

    return {
        "profile": profile,
        "stt_provider": stt_provider,
        "stt_model": stt_model,
        "stt_language": stt_language,
        "stt_keyterms": stt_keyterms,
        "tts_provider": tts_provider,
        "tts_model": tts_model,
        "tts_voice": tts_voice,
        "tts_speed": tts_speed,
        "tts_sanitize_mode": tts_sanitize_mode,
        "conversation_mode": conversation_mode,
        "conversation_provider": conversation_provider,
        "conversation_model": conversation_model,
        "conversation_voice": conversation_voice,
        "conversation_turn_mode": conversation_turn_mode,
        "conversation_confirm_dispatch": conversation_confirm_dispatch,
        "cloud_opt_in": cloud_opt_in,
    }


def _strip_markdown_tables(text: str) -> str:
    """Replace pipe-delimited markdown tables with a concise spoken placeholder."""
    lines = text.splitlines()
    out: list[str] = []
    idx = 0
    while idx < len(lines):
        if idx + 1 < len(lines) and "|" in lines[idx] and _TABLE_SEP_RE.match(lines[idx + 1]):
            idx += 2
            while idx < len(lines) and "|" in lines[idx] and lines[idx].strip():
                idx += 1
            out.append("Table omitted.")
            continue
        out.append(lines[idx])
        idx += 1
    return "\n".join(out)


def sanitize_text_for_speech(
    text: str,
    *,
    mode: str = DEFAULT_SANITIZE_MODE,
    max_chars: int = MAX_TTS_SPEECH_CHARS,
) -> str:
    """Transform assistant markdown into concise, secret-safe spoken prose.

    Leaves the stored message untouched. In ``speech_safe`` mode (default),
    fenced code blocks, markdown tables, raw URLs, and secret-like tokens are
    omitted or redacted so read-aloud is pleasant for the ear and never speaks
    credentials. Even in ``plain`` mode, secret-like tokens are still redacted.
    """
    if not text:
        return ""
    cleaned = _PRIVATE_KEY_RE.sub("Redacted private key.", text)
    cleaned = _SECRET_TOKEN_RE.sub("redacted secret", cleaned)

    if mode != "plain":
        cleaned = _FENCED_CODE_RE.sub(lambda m: f"{m.group(1)}Code block omitted.\n", cleaned)
        cleaned = _strip_markdown_tables(cleaned)
        cleaned = _MARKDOWN_LINK_RE.sub(r"\1", cleaned)
        cleaned = _BARE_URL_RE.sub("link", cleaned)
        cleaned = _INLINE_CODE_RE.sub(
            lambda m: (
                m.group(1) if len(m.group(1)) <= 48 and "/" not in m.group(1) else "code snippet"
            ),
            cleaned,
        )
        cleaned = _HEADING_PREFIX_RE.sub(r"\1", cleaned)
        cleaned = _BLOCKQUOTE_PREFIX_RE.sub(r"\1", cleaned)
        cleaned = _LIST_BULLET_RE.sub(r"\1", cleaned)
        cleaned = _EMPHASIS_RE.sub("", cleaned)

    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    cleaned = cleaned.strip()

    if len(cleaned) > max_chars:
        truncated = cleaned[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:")
        cleaned = f"{truncated}." if truncated else cleaned[:max_chars]
    return cleaned
