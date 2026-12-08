/**
 * Client-side voice preferences, server sync, provider resolution, and speech-safe
 * text sanitization for Dictation (STT) and Read Aloud (TTS).
 *
 * Non-secret settings only: API keys remain strictly on the server and are never
 * stored in localStorage or serialized to clients. Default posture preserves local
 * / browser dictation and browser read-aloud; cloud speech requires explicit opt-in
 * and never triggers silent fallback from local to cloud or between paid providers.
 */

import { useSyncExternalStore } from "react";
import {
  parseVoiceCapabilities,
  type VoiceCapabilities,
  type VoiceProviderCapability,
} from "./capabilities";
import { hostFetch } from "./host";

export type VoiceSanitizeMode = "speech_safe" | "plain";
export type VoiceConversationMode = "cascaded" | "live";
export type VoiceConversationTurnMode = "manual" | "silence";

export interface VoicePreferences {
  profile: string;
  stt_provider: string;
  stt_model: string | null;
  stt_language: string | null;
  stt_keyterms: string[];
  tts_provider: string;
  tts_model: string | null;
  tts_voice: string | null;
  tts_speed: number;
  tts_sanitize_mode: VoiceSanitizeMode;
  conversation_mode: VoiceConversationMode;
  conversation_provider: string;
  conversation_model: string | null;
  conversation_voice: string | null;
  conversation_turn_mode: VoiceConversationTurnMode;
  conversation_confirm_dispatch: boolean;
  cloud_opt_in: boolean;
}

export const VOICE_PREFERENCES_STORAGE_KEY = "omnigent.voice.preferences.v1";

export const DEFAULT_VOICE_PREFERENCES: VoicePreferences = {
  profile: "local",
  stt_provider: "auto",
  stt_model: null,
  stt_language: null,
  stt_keyterms: [],
  tts_provider: "browser",
  tts_model: null,
  tts_voice: null,
  tts_speed: 1.0,
  tts_sanitize_mode: "speech_safe",
  conversation_mode: "cascaded",
  conversation_provider: "cascaded",
  conversation_model: null,
  conversation_voice: null,
  conversation_turn_mode: "manual",
  conversation_confirm_dispatch: true,
  cloud_opt_in: false,
};

const VALID_STT_PROVIDERS = new Set([
  "auto",
  "browser",
  "sherpa",
  "remote",
  "openai",
  "elevenlabs",
  "fake",
]);
const VALID_TTS_PROVIDERS = new Set(["browser", "openai", "elevenlabs", "fake"]);
const VALID_CONVERSATION_PROVIDERS = new Set(["cascaded", "openai-live"]);
const CLOUD_PROVIDERS = new Set(["openai", "openai-live", "elevenlabs"]);

export function isCloudVoiceProvider(providerId: string): boolean {
  return CLOUD_PROVIDERS.has(providerId.toLowerCase());
}

export function normalizeVoicePreferences(raw: unknown): VoicePreferences {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
    return { ...DEFAULT_VOICE_PREFERENCES };
  }
  const obj = raw as Record<string, unknown>;
  const profile =
    typeof obj.profile === "string" && obj.profile.trim()
      ? obj.profile.trim()
      : DEFAULT_VOICE_PREFERENCES.profile;
  const sttRaw = typeof obj.stt_provider === "string" ? obj.stt_provider.trim().toLowerCase() : "";
  const stt_provider = VALID_STT_PROVIDERS.has(sttRaw)
    ? sttRaw
    : DEFAULT_VOICE_PREFERENCES.stt_provider;
  const stt_model =
    typeof obj.stt_model === "string" && obj.stt_model.trim() ? obj.stt_model.trim() : null;
  const stt_language =
    typeof obj.stt_language === "string" && obj.stt_language.trim()
      ? obj.stt_language.trim()
      : null;
  const stt_keyterms = Array.isArray(obj.stt_keyterms)
    ? obj.stt_keyterms
        .filter((k): k is string => typeof k === "string")
        .map((k) => k.trim())
        .filter((k) => k.length > 0 && k.length <= 64)
        .slice(0, 50)
    : [];

  const ttsRaw = typeof obj.tts_provider === "string" ? obj.tts_provider.trim().toLowerCase() : "";
  const tts_provider = VALID_TTS_PROVIDERS.has(ttsRaw)
    ? ttsRaw
    : DEFAULT_VOICE_PREFERENCES.tts_provider;
  const tts_model =
    typeof obj.tts_model === "string" && obj.tts_model.trim() ? obj.tts_model.trim() : null;
  const tts_voice =
    typeof obj.tts_voice === "string" && obj.tts_voice.trim() ? obj.tts_voice.trim() : null;
  const rawSpeed = typeof obj.tts_speed === "number" ? obj.tts_speed : 1.0;
  const tts_speed = Number.isFinite(rawSpeed)
    ? Math.round(Math.max(0.5, Math.min(2.0, rawSpeed)) * 100) / 100
    : 1.0;
  const tts_sanitize_mode: VoiceSanitizeMode =
    obj.tts_sanitize_mode === "plain" ? "plain" : "speech_safe";
  const conversation_mode: VoiceConversationMode =
    obj.conversation_mode === "live" ? "live" : "cascaded";
  const convProvRaw =
    typeof obj.conversation_provider === "string"
      ? obj.conversation_provider.trim().toLowerCase()
      : "";
  const conversation_provider = VALID_CONVERSATION_PROVIDERS.has(convProvRaw)
    ? convProvRaw
    : conversation_mode === "live"
      ? "openai-live"
      : "cascaded";
  const conversation_model =
    typeof obj.conversation_model === "string" && obj.conversation_model.trim()
      ? obj.conversation_model.trim()
      : null;
  const conversation_voice =
    typeof obj.conversation_voice === "string" && obj.conversation_voice.trim()
      ? obj.conversation_voice.trim()
      : null;
  const conversation_turn_mode: VoiceConversationTurnMode =
    obj.conversation_turn_mode === "silence" ? "silence" : "manual";
  const conversation_confirm_dispatch = obj.conversation_confirm_dispatch !== false;
  const cloud_opt_in = obj.cloud_opt_in === true;

  return {
    profile,
    stt_provider,
    stt_model,
    stt_language,
    stt_keyterms,
    tts_provider,
    tts_model,
    tts_voice,
    tts_speed,
    tts_sanitize_mode,
    conversation_mode,
    conversation_provider,
    conversation_model,
    conversation_voice,
    conversation_turn_mode,
    conversation_confirm_dispatch,
    cloud_opt_in,
  };
}

let cachedPrefs: VoicePreferences | null = null;
let liveCapabilities: VoiceCapabilities | null = null;
const listeners = new Set<() => void>();
const capListeners = new Set<() => void>();

function notifyListeners(): void {
  for (const listener of listeners) listener();
}

export function setLiveVoiceCapabilities(caps: VoiceCapabilities | null): void {
  liveCapabilities = caps;
  for (const listener of capListeners) listener();
}

function subscribeLiveCapabilities(listener: () => void): () => void {
  capListeners.add(listener);
  return () => {
    capListeners.delete(listener);
  };
}

/** Return the latest live voice capabilities, falling back to boot ``/v1/info``. */
export function useLiveVoiceCapabilities(
  bootCaps: VoiceCapabilities | null | undefined,
): VoiceCapabilities | null {
  const live = useSyncExternalStore(
    subscribeLiveCapabilities,
    () => liveCapabilities,
    () => null,
  );
  return live ?? bootCaps ?? null;
}

export function readVoicePreferences(): VoicePreferences {
  if (cachedPrefs !== null) return cachedPrefs;
  if (typeof window === "undefined") return DEFAULT_VOICE_PREFERENCES;
  try {
    const raw = window.localStorage.getItem(VOICE_PREFERENCES_STORAGE_KEY);
    if (!raw) {
      cachedPrefs = { ...DEFAULT_VOICE_PREFERENCES };
      return cachedPrefs;
    }
    cachedPrefs = normalizeVoicePreferences(JSON.parse(raw));
    return cachedPrefs;
  } catch {
    cachedPrefs = { ...DEFAULT_VOICE_PREFERENCES };
    return cachedPrefs;
  }
}

export function writeVoicePreferences(next: VoicePreferences): VoicePreferences {
  const normalized = normalizeVoicePreferences(next);
  cachedPrefs = normalized;
  if (typeof window !== "undefined") {
    try {
      window.localStorage.setItem(VOICE_PREFERENCES_STORAGE_KEY, JSON.stringify(normalized));
    } catch {
      // localStorage quota or privacy mode should not break voice settings.
    }
  }
  notifyListeners();
  return normalized;
}

export function resetVoicePreferencesCache(): void {
  cachedPrefs = null;
  liveCapabilities = null;
  notifyListeners();
  for (const listener of capListeners) listener();
}

function subscribeVoicePreferences(listener: () => void): () => void {
  listeners.add(listener);
  if (typeof window === "undefined") {
    return () => {
      listeners.delete(listener);
    };
  }
  const onStorage = (event: StorageEvent) => {
    if (event.key === VOICE_PREFERENCES_STORAGE_KEY) {
      cachedPrefs = null;
      listener();
    }
  };
  window.addEventListener("storage", onStorage);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", onStorage);
  };
}

export function useVoicePreferences(): VoicePreferences {
  return useSyncExternalStore(
    subscribeVoicePreferences,
    readVoicePreferences,
    () => DEFAULT_VOICE_PREFERENCES,
  );
}

/** Load persisted voice preferences from the server and update the local cache. */
export async function fetchVoiceSettings(): Promise<VoicePreferences | null> {
  try {
    const res = await hostFetch("/v1/settings/voice", undefined, { hostless: true });
    if (!res.ok) return null;
    const data = normalizeVoicePreferences(await res.json());
    return writeVoicePreferences(data);
  } catch {
    return null;
  }
}

/** Persist non-secret voice preferences to the server (and local cache). */
export async function saveVoiceSettings(next: VoicePreferences): Promise<VoicePreferences> {
  const normalized = writeVoicePreferences(next);
  const res = await hostFetch(
    "/v1/settings/voice",
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(normalized),
    },
    { hostless: true },
  );
  if (!res.ok) {
    throw new Error(`Failed to save voice settings (${res.status})`);
  }
  const saved = normalizeVoicePreferences(await res.json());
  return writeVoicePreferences(saved);
}

/** Refresh live sanitized voice capabilities from the server. */
export async function fetchVoiceCapabilities(): Promise<VoiceCapabilities | null> {
  try {
    const res = await hostFetch("/v1/voice/capabilities", undefined, { hostless: true });
    if (!res.ok) return null;
    const caps = parseVoiceCapabilities(await res.json());
    if (caps) setLiveVoiceCapabilities(caps);
    return caps;
  } catch {
    return null;
  }
}

/**
 * Save a cloud voice provider API key write-only in the server's secret store
 * (OS keychain / 0600 file). The key is never persisted client-side or echoed back.
 */
export async function saveVoiceProviderCredential(
  providerId: string,
  apiKey: string,
): Promise<VoiceCapabilities> {
  const res = await hostFetch(
    `/v1/voice/providers/${encodeURIComponent(providerId)}/credential`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_key: apiKey.trim() }),
    },
    { hostless: true },
  );
  if (!res.ok) {
    let detail = `Failed to save API key (${res.status})`;
    try {
      const body = (await res.json()) as { detail?: unknown };
      if (typeof body.detail === "string" && body.detail.trim()) detail = body.detail;
    } catch {
      // Non-JSON error body.
    }
    throw new Error(detail);
  }
  const caps = parseVoiceCapabilities(await res.json());
  if (!caps) throw new Error("Server returned invalid voice capabilities.");
  setLiveVoiceCapabilities(caps);
  return caps;
}

/** Remove a saved cloud voice provider API key from the server's secret store. */
export async function removeVoiceProviderCredential(
  providerId: string,
): Promise<VoiceCapabilities> {
  const res = await hostFetch(
    `/v1/voice/providers/${encodeURIComponent(providerId)}/credential`,
    { method: "DELETE" },
    { hostless: true },
  );
  if (!res.ok) {
    let detail = `Failed to remove API key (${res.status})`;
    try {
      const body = (await res.json()) as { detail?: unknown };
      if (typeof body.detail === "string" && body.detail.trim()) detail = body.detail;
    } catch {
      // Non-JSON error body.
    }
    throw new Error(detail);
  }
  const caps = parseVoiceCapabilities(await res.json());
  if (!caps) throw new Error("Server returned invalid voice capabilities.");
  setLiveVoiceCapabilities(caps);
  return caps;
}

export interface EffectiveSttSelection {
  /** ``"auto"`` preserves legacy default dictation path; explicit ids target that provider. */
  provider: string;
  model: string | null;
  language: string | null;
  keyterms: string[];
  isCloud: boolean;
  /** Non-null when an explicit selection cannot run and must fail closed. */
  blockedReason: string | null;
  label: string;
  dataDestination: string;
}

export function findProvider(
  providers: readonly VoiceProviderCapability[] | undefined,
  id: string,
): VoiceProviderCapability | undefined {
  return providers?.find((p) => p.id === id);
}

export function unavailableReasonText(reason: string | null, providerId: string): string {
  switch (reason) {
    case "api_key_missing":
      return providerId === "openai"
        ? "Set OPENAI_API_KEY on the server to enable OpenAI voice."
        : providerId === "elevenlabs"
          ? "Set ELEVENLABS_API_KEY on the server to enable ElevenLabs voice."
          : "Server API key is not configured.";
    case "cloud_disabled":
      return "Cloud voice providers are disabled by server policy (local-only mode).";
    case "voice_disabled":
      return "Voice features are disabled on this server.";
    case "provider_disabled":
      return "This voice provider is disabled on the server.";
    case "extra_not_installed":
      return "Install the omnigent[dictation] extra on the server to use local Sherpa.";
    case "models_missing":
      return "Download local dictation models on the server to use Sherpa.";
    case "remote_url_missing":
      return "Set OMNIGENT_DICTATION_REMOTE_URL on the server to use a remote worker.";
    default:
      return "This voice provider is currently unavailable on the server.";
  }
}

/**
 * Resolve the effective STT provider for the composer mic button.
 *
 * Guarantees:
 * - Default ``auto`` stays on the existing local/browser path with zero cloud calls.
 * - Cloud providers require explicit selection + ``cloud_opt_in === true`` + server readiness.
 * - Never silently substitutes another paid/external provider when blocked.
 */
export function resolveEffectiveStt(
  prefs: VoicePreferences,
  caps: VoiceCapabilities | null | undefined,
): EffectiveSttSelection {
  const provider = prefs.stt_provider || "auto";
  if (provider === "auto") {
    return {
      provider: "auto",
      model: null,
      language: prefs.stt_language,
      keyterms: prefs.stt_keyterms,
      isCloud: false,
      blockedReason: null,
      label: "Local / Browser",
      dataDestination: "Browser or local server",
    };
  }

  const isCloud = isCloudVoiceProvider(provider);
  const descriptor = findProvider(caps?.transcription_providers, provider);
  const label = descriptor?.label ?? provider;
  const dataDestination =
    descriptor?.data_destination ?? (isCloud ? `${label} API` : "Local server");

  if (provider === "browser") {
    return {
      provider: "browser",
      model: null,
      language: prefs.stt_language,
      keyterms: [],
      isCloud: false,
      blockedReason: null,
      label,
      dataDestination,
    };
  }

  if (caps && !caps.enabled) {
    return {
      provider,
      model: prefs.stt_model,
      language: prefs.stt_language,
      keyterms: prefs.stt_keyterms,
      isCloud,
      blockedReason: unavailableReasonText("voice_disabled", provider),
      label,
      dataDestination,
    };
  }

  if (isCloud && !prefs.cloud_opt_in) {
    return {
      provider,
      model: prefs.stt_model,
      language: prefs.stt_language,
      keyterms: prefs.stt_keyterms,
      isCloud: true,
      blockedReason:
        "Enable cloud voice opt-in in Settings → Voice before streaming audio to an external provider.",
      label,
      dataDestination,
    };
  }

  if (descriptor && !descriptor.available) {
    return {
      provider,
      model: prefs.stt_model,
      language: prefs.stt_language,
      keyterms: prefs.stt_keyterms,
      isCloud,
      blockedReason: unavailableReasonText(descriptor.unavailable_reason, provider),
      label,
      dataDestination,
    };
  }

  if (!descriptor && isCloud) {
    return {
      provider,
      model: prefs.stt_model,
      language: prefs.stt_language,
      keyterms: prefs.stt_keyterms,
      isCloud: true,
      blockedReason: "Server does not advertise cloud voice capabilities.",
      label,
      dataDestination,
    };
  }

  const allowedModels = descriptor?.models ?? [];
  const chosenModel =
    prefs.stt_model && (allowedModels.length === 0 || allowedModels.includes(prefs.stt_model))
      ? prefs.stt_model
      : (descriptor?.default_model ?? null);

  return {
    provider,
    model: chosenModel,
    language: prefs.stt_language,
    keyterms: prefs.stt_keyterms,
    isCloud,
    blockedReason: null,
    label,
    dataDestination,
  };
}

export interface EffectiveTtsSelection {
  provider: string;
  model: string | null;
  voice: string | null;
  speed: number;
  sanitizeMode: VoiceSanitizeMode;
  isCloud: boolean;
  blockedReason: string | null;
  label: string;
}

export function resolveEffectiveTts(
  prefs: VoicePreferences,
  caps: VoiceCapabilities | null | undefined,
): EffectiveTtsSelection {
  const provider = prefs.tts_provider || "browser";
  const isCloud = isCloudVoiceProvider(provider);
  const descriptor = findProvider(caps?.synthesis_providers, provider);
  const label = descriptor?.label ?? provider;

  if (provider === "browser") {
    return {
      provider: "browser",
      model: null,
      voice: prefs.tts_voice,
      speed: prefs.tts_speed,
      sanitizeMode: prefs.tts_sanitize_mode,
      isCloud: false,
      blockedReason: null,
      label,
    };
  }

  if (isCloud && !prefs.cloud_opt_in) {
    return {
      provider,
      model: prefs.tts_model,
      voice: prefs.tts_voice,
      speed: prefs.tts_speed,
      sanitizeMode: prefs.tts_sanitize_mode,
      isCloud: true,
      blockedReason:
        "Enable cloud voice opt-in in Settings → Voice before sending text to an external speech provider.",
      label,
    };
  }

  if (descriptor && !descriptor.available) {
    return {
      provider,
      model: prefs.tts_model,
      voice: prefs.tts_voice,
      speed: prefs.tts_speed,
      sanitizeMode: prefs.tts_sanitize_mode,
      isCloud,
      blockedReason: unavailableReasonText(descriptor.unavailable_reason, provider),
      label,
    };
  }

  if (!descriptor && isCloud) {
    return {
      provider,
      model: prefs.tts_model,
      voice: prefs.tts_voice,
      speed: prefs.tts_speed,
      sanitizeMode: prefs.tts_sanitize_mode,
      isCloud: true,
      blockedReason: "Server does not advertise cloud speech synthesis.",
      label,
    };
  }

  const allowedModels = descriptor?.models ?? [];
  const chosenModel =
    prefs.tts_model && (allowedModels.length === 0 || allowedModels.includes(prefs.tts_model))
      ? prefs.tts_model
      : (descriptor?.default_model ?? null);

  const allowedVoices = new Set((descriptor?.voices ?? []).map((v) => v.id));
  const chosenVoice =
    prefs.tts_voice && (allowedVoices.size === 0 || allowedVoices.has(prefs.tts_voice))
      ? prefs.tts_voice
      : (descriptor?.default_voice ?? null);

  return {
    provider,
    model: chosenModel,
    voice: chosenVoice,
    speed: prefs.tts_speed,
    sanitizeMode: prefs.tts_sanitize_mode,
    isCloud,
    blockedReason: null,
    label,
  };
}

export interface EffectiveConversationSelection {
  mode: VoiceConversationMode;
  provider: string;
  model: string | null;
  voice: string | null;
  turnMode: VoiceConversationTurnMode;
  confirmDispatch: boolean;
  isCloud: boolean;
  blockedReason: string | null;
  label: string;
  dataDestination: string;
}

export function resolveEffectiveConversation(
  prefs: VoicePreferences,
  caps: VoiceCapabilities | null | undefined,
  modeOverride?: VoiceConversationMode,
): EffectiveConversationSelection {
  const mode = modeOverride ?? prefs.conversation_mode;
  if (mode === "cascaded") {
    const stt = resolveEffectiveStt(prefs, caps);
    const tts = resolveEffectiveTts(prefs, caps);
    const blockedReason = stt.blockedReason ?? tts.blockedReason;
    return {
      mode: "cascaded",
      provider: "cascaded",
      model: stt.model,
      voice: tts.voice,
      turnMode: prefs.conversation_turn_mode,
      confirmDispatch: prefs.conversation_confirm_dispatch,
      isCloud: stt.isCloud || tts.isCloud,
      blockedReason,
      label: `Turn-based (${stt.label} → Agent → ${tts.label})`,
      dataDestination:
        stt.isCloud || tts.isCloud ? `${stt.dataDestination} / ${tts.label}` : "Local / Browser",
    };
  }

  const descriptor = findProvider(caps?.conversation_providers, "openai-live");
  const label = descriptor?.label ?? "OpenAI GPT-Live (WebRTC + Sideband)";
  const dataDestination =
    descriptor?.data_destination ?? "OpenAI Realtime WebRTC + server sideband";

  if (caps && !caps.enabled) {
    return {
      mode: "live",
      provider: "openai-live",
      model: prefs.conversation_model,
      voice: prefs.conversation_voice,
      turnMode: prefs.conversation_turn_mode,
      confirmDispatch: prefs.conversation_confirm_dispatch,
      isCloud: true,
      blockedReason: unavailableReasonText("voice_disabled", "openai"),
      label,
      dataDestination,
    };
  }
  if (!prefs.cloud_opt_in) {
    return {
      mode: "live",
      provider: "openai-live",
      model: prefs.conversation_model,
      voice: prefs.conversation_voice,
      turnMode: prefs.conversation_turn_mode,
      confirmDispatch: prefs.conversation_confirm_dispatch,
      isCloud: true,
      blockedReason:
        "Enable cloud voice opt-in in Settings → Voice before starting a GPT-Live WebRTC session.",
      label,
      dataDestination,
    };
  }
  if (descriptor && !descriptor.available) {
    return {
      mode: "live",
      provider: "openai-live",
      model: prefs.conversation_model,
      voice: prefs.conversation_voice,
      turnMode: prefs.conversation_turn_mode,
      confirmDispatch: prefs.conversation_confirm_dispatch,
      isCloud: true,
      blockedReason: unavailableReasonText(descriptor.unavailable_reason, "openai"),
      label,
      dataDestination,
    };
  }
  if (!descriptor) {
    return {
      mode: "live",
      provider: "openai-live",
      model: prefs.conversation_model,
      voice: prefs.conversation_voice,
      turnMode: prefs.conversation_turn_mode,
      confirmDispatch: prefs.conversation_confirm_dispatch,
      isCloud: true,
      blockedReason: "Server does not advertise OpenAI GPT-Live conversation capabilities.",
      label,
      dataDestination,
    };
  }

  const allowedModels = descriptor.models ?? [];
  const chosenModel =
    prefs.conversation_model &&
    (allowedModels.length === 0 || allowedModels.includes(prefs.conversation_model))
      ? prefs.conversation_model
      : (descriptor.default_model ?? "gpt-live-1.1");
  const allowedVoices = new Set((descriptor.voices ?? []).map((v) => v.id));
  const chosenVoice =
    prefs.conversation_voice &&
    (allowedVoices.size === 0 || allowedVoices.has(prefs.conversation_voice))
      ? prefs.conversation_voice
      : (descriptor.default_voice ?? "coral");

  return {
    mode: "live",
    provider: "openai-live",
    model: chosenModel,
    voice: chosenVoice,
    turnMode: prefs.conversation_turn_mode,
    confirmDispatch: prefs.conversation_confirm_dispatch,
    isCloud: true,
    blockedReason: null,
    label,
    dataDestination,
  };
}

const FENCED_CODE_RE =
  /(^|\n)[ \t]*(?:```|~~~)[^\n]*\n[\s\S]*?(?:\n[ \t]*(?:```|~~~)[ \t]*(?=\n|$)|$)/g;
const PRIVATE_KEY_RE =
  /-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+PRIVATE KEY-----/gi;
const SECRET_TOKEN_RE =
  /\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b|\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[A-Za-z0-9-]{12,}\b|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b|\bBearer\s+[A-Za-z0-9._~+/=-]{16,}/gi;
const MARKDOWN_LINK_RE = /\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g;
const BARE_URL_RE = /https?:\/\/[^\s<>()"']+/g;
const INLINE_CODE_RE = /`([^`\n]+)`/g;
const HEADING_RE = /(^|\n)[ \t]*#{1,6}[ \t]+/g;
const BLOCKQUOTE_RE = /(^|\n)[ \t]*>[ \t]?/g;
const BULLET_RE = /(^|\n)[ \t]*[-*+][ \t]+/g;
const TABLE_SEP_RE = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/;
const EMPHASIS_RE = /(\*\*|__|\*|~~)/g;

function stripMarkdownTables(text: string): string {
  const lines = text.split("\n");
  const out: string[] = [];
  let i = 0;
  while (i < lines.length) {
    if (i + 1 < lines.length && lines[i].includes("|") && TABLE_SEP_RE.test(lines[i + 1])) {
      i += 2;
      while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
        i += 1;
      }
      out.push("Table omitted.");
      continue;
    }
    out.push(lines[i]);
    i += 1;
  }
  return out.join("\n");
}

/** Client-side mirror of server speech-safe sanitization (used for Browser TTS). */
export function sanitizeTextForSpeech(
  text: string,
  mode: VoiceSanitizeMode = "speech_safe",
  maxChars = 4096,
): string {
  if (!text) return "";
  let cleaned = text
    .replace(PRIVATE_KEY_RE, "Redacted private key.")
    .replace(SECRET_TOKEN_RE, "redacted secret");

  if (mode !== "plain") {
    cleaned = cleaned.replace(FENCED_CODE_RE, "$1Code block omitted.\n");
    cleaned = stripMarkdownTables(cleaned);
    cleaned = cleaned.replace(MARKDOWN_LINK_RE, "$1");
    cleaned = cleaned.replace(BARE_URL_RE, "link");
    cleaned = cleaned.replace(INLINE_CODE_RE, (_m, inner: string) =>
      inner.length <= 48 && !inner.includes("/") ? inner : "code snippet",
    );
    cleaned = cleaned
      .replace(HEADING_RE, "$1")
      .replace(BLOCKQUOTE_RE, "$1")
      .replace(BULLET_RE, "$1")
      .replace(EMPHASIS_RE, "");
  }

  cleaned = cleaned
    .replace(/[ \t]{2,}/g, " ")
    .replace(/\n{3,}/g, "\n\n")
    .trim();

  if (cleaned.length > maxChars) {
    const cut = cleaned.slice(0, maxChars - 1);
    const lastSpace = cut.lastIndexOf(" ");
    cleaned = `${(lastSpace > 0 ? cut.slice(0, lastSpace) : cut).replace(/[ ,;:]+$/, "")}.`;
  }
  return cleaned;
}
