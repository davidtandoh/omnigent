import { settingsEntry, settingsEntryFamily } from "./types";

export const VOICE_CLOUD_OPT_IN_ENTRY = settingsEntry({
  id: "voice-cloud-opt-in",
  section: "voice",
  label: "Allow cloud voice providers",
  description:
    "Explicitly opt in to streaming audio or text to configured cloud providers (OpenAI, ElevenLabs). Browser dictation may use the browser’s speech service.",
  keywords: ["voice", "cloud", "privacy", "openai", "elevenlabs", "opt-in", "audio"],
});

export const VOICE_STT_PROVIDER_ENTRY = settingsEntry({
  id: "voice-stt-provider",
  section: "voice",
  label: "Dictation provider",
  description:
    "Choose which speech-to-text provider backs the composer microphone (browser speech service or server, OpenAI Realtime, or ElevenLabs Scribe).",
  keywords: ["dictation", "stt", "microphone", "speech to text", "openai", "elevenlabs", "sherpa"],
  parts: { select: "Dictation provider", customize: "Customize dictation" },
  presence: { customize: { states: ["using a preset"] } },
  overlays: { select: { runtimeChoices: { fixed: ["Auto (Browser speech service or server)"] } } },
  focus: "select",
});

export const VOICE_STT_LANGUAGE_ENTRY = settingsEntry({
  id: "voice-stt-language",
  section: "voice",
  label: "Dictation language",
  description:
    "Optional BCP-47 or ISO-639 language hint (for example en or en-GB). Leave blank to auto-detect.",
  keywords: ["dictation", "language", "locale", "accent", "voice"],
});

export const VOICE_STT_KEYTERMS_ENTRY = settingsEntry({
  id: "voice-stt-keyterms",
  section: "voice",
  label: "Technical vocabulary hints",
  description:
    "Comma-separated repository names, acronyms, or technical terms passed as recognition hints where supported.",
  keywords: ["dictation", "keyterms", "vocabulary", "jargon", "hints", "prompt"],
});

export const VOICE_TTS_PROVIDER_ENTRY = settingsEntry({
  id: "voice-tts-provider",
  section: "voice",
  label: "Read-aloud provider",
  description:
    "Choose which text-to-speech provider reads completed assistant replies aloud (Browser, OpenAI, or ElevenLabs).",
  keywords: ["read aloud", "tts", "text to speech", "speaker", "openai", "elevenlabs", "voice"],
  parts: { select: "Read-aloud provider", customize: "Customize read aloud" },
  presence: { customize: { states: ["using a preset"] } },
  overlays: { select: { runtimeChoices: { fixed: ["Browser Speech Synthesis"] } } },
  focus: "select",
});

export const VOICE_TTS_SPEED_ENTRY = settingsEntry({
  id: "voice-tts-speed",
  section: "voice",
  label: "Speaking speed",
  description: "Playback rate for the selected speech provider.",
  keywords: ["read aloud", "speed", "rate", "pace", "tts"],
  overlays: { select: { runtimeChoices: {} } },
  parts: { select: "Speaking speed" },
  focus: "select",
});

export const VOICE_CONVERSATION_MODE_ENTRY = settingsEntry({
  id: "voice-conversation-mode",
  section: "voice",
  label: "Default conversation mode",
  description:
    "Choose whether the composer Voice Conversation panel opens in Turn-based (Cascaded STT → Agent → TTS) or Live (OpenAI Realtime WebRTC + Sideband).",
  keywords: ["conversation", "live", "cascaded", "realtime", "webrtc", "voice"],
  choices: [
    "Turn-based (STT → Agent → TTS)",
    "Live (OpenAI Realtime WebRTC)",
    "Live (OpenAI Realtime WebRTC) (Unavailable)",
  ],
});

export const VOICE_CONVERSATION_INSTRUCTIONS_ENTRY = settingsEntry({
  id: "voice-conversation-instructions",
  section: "voice",
  label: "Live voice style instructions",
  description:
    "Optional tone, brevity, or vocabulary preferences appended after Omnigent’s core voice and approval rules (max 500 characters).",
  keywords: ["conversation", "live", "prompt", "instructions", "style", "persona", "tone"],
});

export const VOICE_CONVERSATION_TURN_MODE_ENTRY = settingsEntry({
  id: "voice-conversation-turn-mode",
  section: "voice",
  label: "Turn-based commit policy",
  description:
    "In Turn-based mode, either confirm & send each spoken turn manually (allows long thinking pauses) or auto-send after a silence pause.",
  keywords: ["conversation", "turn", "push to talk", "manual", "silence", "pause"],
  choices: ["Manual confirm (Push-to-talk)", "Auto-send after silence pause"],
});

export const VOICE_CONVERSATION_LIVE_DISPATCH_ENTRY = settingsEntry({
  id: "voice-conversation-live-dispatch",
  section: "voice",
  label: "Live dispatch",
  description:
    "Default dispatch policy for Live voice turns. You can also toggle per-session in the Live voice dock; !shell commands stay blocked and protected coding-session approvals still appear in the chat UI.",
  keywords: [
    "conversation",
    "live",
    "dispatch",
    "auto-dispatch",
    "auto dispatch",
    "confirm",
    "confirmation",
    "voice",
  ],
  choices: [
    "Confirm before dispatch",
    "Auto-dispatch turns",
    "Auto-dispatch turns (Disabled by server policy)",
  ],
});

export const VOICE_CONVERSATION_PROFILE_ENTRY = settingsEntry({
  id: "voice-conversation-profile",
  section: "voice",
  label: "Live conversation profile",
  description: "Choose a server-authorized OpenAI Realtime model and voice.",
  keywords: ["live", "conversation", "profile", "realtime"],
  overlays: { select: { runtimeChoices: { fixed: ["Custom"] } } },
  parts: { select: "Live conversation profile" },
  focus: "select",
});

export const VOICE_REFRESH_STATUS_ENTRY = settingsEntry({
  id: "voice-refresh-status",
  section: "voice",
  label: "Refresh status",
  description: "Reload the server's voice settings and provider status.",
  keywords: ["voice", "provider", "reload"],
  parts: { retry: "Retry" },
  presence: { retry: { states: ["load failed"] } },
});

export const VOICE_SERVER_PROFILE_ENTRY = settingsEntry({
  id: "voice-server-profile",
  section: "voice",
  label: "Server voice profile",
  description: "Apply a server-defined preset combining dictation and read-aloud settings.",
  keywords: ["voice", "provider", "preset"],
  overlays: { select: { runtimeChoices: {} } },
  parts: { select: "Server voice profile" },
  focus: "select",
});

export const VOICE_READ_ALOUD_TEST_ENTRY = settingsEntry({
  id: "voice-read-aloud-test",
  section: "voice",
  label: "Read-aloud test",
  description: "Play a sample using the selected read-aloud settings.",
  keywords: ["voice", "read aloud", "sample"],
  parts: { play: "Test read aloud" },
  nameAlternatives: { play: { prepared: "Play prepared audio", stop: "Stop test" } },
});

export const VOICE_SERVER_PROVIDERS_ENTRY = settingsEntry({
  id: "voice-server-providers",
  section: "voice",
  label: "Server providers",
  description: "Check voice provider readiness and manage saved API keys.",
  keywords: ["voice", "credentials", "api key"],
  regions: {
    credentials: {
      rowActions: {
        configure: "Configure API key",
        replace: "Replace API key",
        remove: "Remove saved key",
        save: "Save key",
        saving: "Saving…",
        cancel: "Cancel",
      },
      rowFields: { key: { before: "", after: " API key" } },
    },
  },
});

const VOICE_PRESET_FIELDS = {
  "voice-stt-model": {
    label: "Dictation model",
    description: "Select the speech-to-text model advertised by the chosen server provider.",
    keywords: ["dictation", "model", "gpt-live-transcribe", "scribe", "stt"],
    custom: "Custom dictation model ID",
  },
  "voice-tts-model": {
    label: "Read-aloud model",
    description: "Select the text-to-speech model advertised by the chosen server provider.",
    keywords: ["read aloud", "tts", "model", "realtime", "elevenlabs"],
    custom: "Custom read-aloud model ID",
  },
  "voice-tts-voice": {
    label: "Read-aloud voice",
    description: "Select the voice used for reading assistant replies aloud.",
    keywords: ["read aloud", "tts", "voice", "coral", "rachel", "speaker"],
    custom: "Custom read-aloud voice ID",
  },
  "voice-conversation-model": {
    label: "Live conversation model",
    description: "Select the OpenAI full-duplex realtime model used for Live WebRTC conversations.",
    keywords: ["conversation", "live", "model", "realtime", "openai"],
    custom: "Custom live conversation model ID",
  },
  "voice-conversation-voice": {
    label: "Live conversation voice",
    description: "Select the voice spoken by the OpenAI Realtime conversation.",
    keywords: ["conversation", "live", "voice", "coral", "realtime"],
    custom: "Custom live conversation voice ID",
  },
} as const;

export type VoicePresetField = keyof typeof VOICE_PRESET_FIELDS;

export const VOICE_PRESET_ENTRIES = settingsEntryFamily({
  key: "voice-presets",
  members: Object.keys(VOICE_PRESET_FIELDS) as VoicePresetField[],
  build: (id) => {
    const { label, description, keywords, custom } = VOICE_PRESET_FIELDS[id];
    return {
      id,
      section: "voice",
      label,
      description,
      keywords,
      parts: { select: label, custom },
      presence: { custom: { states: ["editing a custom ID"] } },
      reachedBy: { custom: "select" },
      focus: "select",
      overlays: { select: { runtimeChoices: { fixed: ["Custom ID…"] } } },
    };
  },
});

export const VOICE_SETTINGS = [
  VOICE_SERVER_PROVIDERS_ENTRY,
  VOICE_REFRESH_STATUS_ENTRY,
  VOICE_SERVER_PROFILE_ENTRY,
  VOICE_READ_ALOUD_TEST_ENTRY,
  VOICE_CLOUD_OPT_IN_ENTRY,
  VOICE_STT_PROVIDER_ENTRY,
  VOICE_PRESET_ENTRIES.entry("voice-stt-model"),
  VOICE_STT_LANGUAGE_ENTRY,
  VOICE_STT_KEYTERMS_ENTRY,
  VOICE_TTS_PROVIDER_ENTRY,
  VOICE_PRESET_ENTRIES.entry("voice-tts-model"),
  VOICE_PRESET_ENTRIES.entry("voice-tts-voice"),
  VOICE_TTS_SPEED_ENTRY,
  VOICE_CONVERSATION_MODE_ENTRY,
  VOICE_PRESET_ENTRIES.entry("voice-conversation-model"),
  VOICE_PRESET_ENTRIES.entry("voice-conversation-voice"),
  VOICE_CONVERSATION_INSTRUCTIONS_ENTRY,
  VOICE_CONVERSATION_TURN_MODE_ENTRY,
  VOICE_CONVERSATION_LIVE_DISPATCH_ENTRY,
  VOICE_CONVERSATION_PROFILE_ENTRY,
] as const;
