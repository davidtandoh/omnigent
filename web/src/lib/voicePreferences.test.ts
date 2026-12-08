import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { VoiceCapabilities } from "./capabilities";
import { buildDictationUrl } from "./dictation";
import {
  DEFAULT_VOICE_PREFERENCES,
  resetVoicePreferencesCache,
  resolveEffectiveStt,
  resolveEffectiveTts,
  sanitizeTextForSpeech,
  writeVoicePreferences,
} from "./voicePreferences";

const SAMPLE_CAPS: VoiceCapabilities = {
  enabled: true,
  allow_cloud: true,
  default_profile: "local",
  default_dictation_engine: "sherpa",
  default_dictation_available: false,
  profiles: [
    {
      id: "local",
      label: "Local / Browser (Default)",
      transcription: { provider: "auto" },
      synthesis: { provider: "browser" },
    },
  ],
  transcription_providers: [
    {
      id: "browser",
      label: "Browser Web Speech",
      roles: ["transcription"],
      available: true,
      unavailable_reason: null,
      external_data: false,
      data_destination: "Browser speech service",
      streaming: true,
      models: [],
      default_model: null,
      voices: [],
      default_voice: null,
      supports_language: true,
      supports_keyterms: false,
      supports_speed: false,
    },
    {
      id: "openai",
      label: "OpenAI Realtime Transcription",
      roles: ["transcription"],
      available: true,
      unavailable_reason: null,
      external_data: true,
      data_destination: "OpenAI API",
      streaming: true,
      models: ["gpt-live-transcribe", "gpt-4o-transcribe"],
      default_model: "gpt-live-transcribe",
      voices: [],
      default_voice: null,
      supports_language: true,
      supports_keyterms: true,
      supports_speed: false,
    },
    {
      id: "elevenlabs",
      label: "ElevenLabs Scribe Realtime",
      roles: ["transcription"],
      available: false,
      unavailable_reason: "api_key_missing",
      external_data: true,
      data_destination: "ElevenLabs API",
      streaming: true,
      models: ["scribe_v3_live", "scribe_v2_realtime"],
      default_model: "scribe_v3_live",
      voices: [],
      default_voice: null,
      supports_language: true,
      supports_keyterms: true,
      supports_speed: false,
    },
  ],
  synthesis_providers: [
    {
      id: "browser",
      label: "Browser Speech Synthesis",
      roles: ["synthesis"],
      available: true,
      unavailable_reason: null,
      external_data: false,
      data_destination: "Local browser",
      streaming: false,
      models: [],
      default_model: null,
      voices: [],
      default_voice: null,
      supports_language: true,
      supports_keyterms: false,
      supports_speed: true,
    },
    {
      id: "openai",
      label: "OpenAI Text-to-Speech",
      roles: ["synthesis"],
      available: true,
      unavailable_reason: null,
      external_data: true,
      data_destination: "OpenAI API",
      streaming: true,
      models: ["gpt-4o-mini-tts", "tts-1"],
      default_model: "gpt-4o-mini-tts",
      voices: [
        { id: "coral", label: "Coral" },
        { id: "nova", label: "Nova" },
      ],
      default_voice: "coral",
      supports_language: false,
      supports_keyterms: false,
      supports_speed: true,
    },
  ],
};

beforeEach(() => {
  window.localStorage?.clear?.();
  resetVoicePreferencesCache();
});

afterEach(() => {
  window.localStorage?.clear?.();
  resetVoicePreferencesCache();
});

describe("voicePreferences provider resolution", () => {
  it("preserves local/browser defaults without cloud calls", () => {
    const stt = resolveEffectiveStt(DEFAULT_VOICE_PREFERENCES, SAMPLE_CAPS);
    expect(stt.provider).toBe("auto");
    expect(stt.isCloud).toBe(false);
    expect(stt.blockedReason).toBeNull();

    const tts = resolveEffectiveTts(DEFAULT_VOICE_PREFERENCES, SAMPLE_CAPS);
    expect(tts.provider).toBe("browser");
    expect(tts.isCloud).toBe(false);
    expect(tts.blockedReason).toBeNull();
  });

  it("blocks cloud STT and TTS until explicit cloud_opt_in is enabled", () => {
    const prefs = writeVoicePreferences({
      ...DEFAULT_VOICE_PREFERENCES,
      stt_provider: "openai",
      tts_provider: "openai",
      cloud_opt_in: false,
    });

    const stt = resolveEffectiveStt(prefs, SAMPLE_CAPS);
    expect(stt.isCloud).toBe(true);
    expect(stt.blockedReason).toContain("cloud voice opt-in");

    const tts = resolveEffectiveTts(prefs, SAMPLE_CAPS);
    expect(tts.isCloud).toBe(true);
    expect(tts.blockedReason).toContain("cloud voice opt-in");
  });

  it("resolves OpenAI STT/TTS cleanly once opted in and fails closed for missing ElevenLabs key", () => {
    const openaiPrefs = writeVoicePreferences({
      ...DEFAULT_VOICE_PREFERENCES,
      stt_provider: "openai",
      stt_model: "gpt-live-transcribe",
      stt_keyterms: ["Omnigent", "Keel"],
      tts_provider: "openai",
      tts_voice: "nova",
      cloud_opt_in: true,
    });
    const stt = resolveEffectiveStt(openaiPrefs, SAMPLE_CAPS);
    expect(stt.blockedReason).toBeNull();
    expect(stt.provider).toBe("openai");
    expect(stt.model).toBe("gpt-live-transcribe");

    const tts = resolveEffectiveTts(openaiPrefs, SAMPLE_CAPS);
    expect(tts.blockedReason).toBeNull();
    expect(tts.voice).toBe("nova");
    expect(tts.model).toBe("gpt-4o-mini-tts");

    const elPrefs = {
      ...openaiPrefs,
      stt_provider: "elevenlabs",
    };
    const elStt = resolveEffectiveStt(elPrefs, SAMPLE_CAPS);
    expect(elStt.blockedReason).toContain("ELEVENLABS_API_KEY");
  });
});

describe("sanitizeTextForSpeech", () => {
  it("omits code blocks, tables, URLs and redacts secrets", () => {
    const input = [
      "### Build passed",
      "Key sk-proj-secretvalue1234567890",
      "```ts\nconsole.log('secret');\n```",
      "| A | B |",
      "| --- | --- |",
      "| 1 | 2 |",
      "Read [the guide](https://example.com/guide) and https://example.com/raw",
    ].join("\n");

    const spoken = sanitizeTextForSpeech(input, "speech_safe");
    expect(spoken).not.toContain("sk-proj-secretvalue1234567890");
    expect(spoken).toContain("redacted secret");
    expect(spoken).toContain("Code block omitted.");
    expect(spoken).not.toContain("console.log");
    expect(spoken).toContain("Table omitted.");
    expect(spoken).not.toContain("https://example.com");
    expect(spoken).toContain("the guide");
  });
});

describe("buildDictationUrl", () => {
  it("appends provider, model, language, and keyterms query params when configured", () => {
    const url = buildDictationUrl({
      provider: "openai",
      model: "gpt-live-transcribe",
      language: "en-GB",
      keyterms: ["Omnigent", "Keel"],
    });
    expect(url).toContain("/v1/dictation/stream");
    expect(url).toContain("provider=openai");
    expect(url).toContain("model=gpt-live-transcribe");
    expect(url).toContain("language=en-GB");
    expect(url).toContain("keyterms=Omnigent%2CKeel");
  });
});
