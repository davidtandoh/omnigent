import { settingsEntry } from "./types";

export const VOICE_CLOUD_OPT_IN_ENTRY = settingsEntry({
  id: "voice-cloud-opt-in",
  section: "voice",
  label: "Allow cloud voice providers",
  description:
    "Explicitly opt in to streaming audio or text to configured cloud providers (OpenAI, ElevenLabs). Local and browser paths remain the default.",
  keywords: ["voice", "cloud", "privacy", "openai", "elevenlabs", "opt-in", "audio"],
});

export const VOICE_STT_PROVIDER_ENTRY = settingsEntry({
  id: "voice-stt-provider",
  section: "voice",
  label: "Dictation provider",
  description:
    "Choose which speech-to-text provider backs the composer microphone (local/browser default, OpenAI Realtime, or ElevenLabs Scribe).",
  keywords: ["dictation", "stt", "microphone", "speech to text", "openai", "elevenlabs", "sherpa"],
});

export const VOICE_STT_MODEL_ENTRY = settingsEntry({
  id: "voice-stt-model",
  section: "voice",
  label: "Dictation model",
  description: "Select the speech-to-text model advertised by the chosen server provider.",
  keywords: ["dictation", "model", "gpt-live-transcribe", "scribe", "stt"],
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
});

export const VOICE_TTS_MODEL_ENTRY = settingsEntry({
  id: "voice-tts-model",
  section: "voice",
  label: "Read-aloud model",
  description: "Select the text-to-speech model advertised by the chosen server provider.",
  keywords: ["read aloud", "tts", "model", "gpt-4o-mini-tts", "elevenlabs"],
});

export const VOICE_TTS_VOICE_ENTRY = settingsEntry({
  id: "voice-tts-voice",
  section: "voice",
  label: "Read-aloud voice",
  description: "Select the voice used for reading assistant replies aloud.",
  keywords: ["read aloud", "tts", "voice", "coral", "rachel", "speaker"],
});

export const VOICE_TTS_SPEED_ENTRY = settingsEntry({
  id: "voice-tts-speed",
  section: "voice",
  label: "Speaking speed",
  description: "Playback rate for read-aloud speech (0.75x to 1.5x).",
  keywords: ["read aloud", "speed", "rate", "pace", "tts"],
});

export const VOICE_TTS_SANITIZE_ENTRY = settingsEntry({
  id: "voice-tts-sanitize",
  section: "voice",
  label: "Speech-safe formatting",
  description:
    "Omit fenced code blocks, tables, and raw URLs and redact secret-like tokens when reading replies aloud. Stored messages are unchanged.",
  keywords: ["read aloud", "sanitize", "code blocks", "secrets", "privacy", "tts"],
});

export const VOICE_CONVERSATION_MODE_ENTRY = settingsEntry({
  id: "voice-conversation-mode",
  section: "voice",
  label: "Default conversation mode",
  description:
    "Choose whether the composer Voice Conversation panel opens in Turn-based (Cascaded STT → Agent → TTS) or Live (OpenAI GPT-Live WebRTC + Sideband).",
  keywords: ["conversation", "live", "cascaded", "gpt-live", "webrtc", "voice"],
});

export const VOICE_CONVERSATION_MODEL_ENTRY = settingsEntry({
  id: "voice-conversation-model",
  section: "voice",
  label: "Live conversation model",
  description:
    "Select the OpenAI full-duplex realtime model used for Live WebRTC conversations (for example gpt-live-1.1).",
  keywords: ["conversation", "live", "model", "gpt-live-1.1", "realtime", "openai"],
});

export const VOICE_CONVERSATION_VOICE_ENTRY = settingsEntry({
  id: "voice-conversation-voice",
  section: "voice",
  label: "Live conversation voice",
  description: "Select the voice spoken by the GPT-Live conversation frontend.",
  keywords: ["conversation", "live", "voice", "coral", "realtime"],
});

export const VOICE_CONVERSATION_TURN_MODE_ENTRY = settingsEntry({
  id: "voice-conversation-turn-mode",
  section: "voice",
  label: "Turn-based commit policy",
  description:
    "In Turn-based mode, either confirm & send each spoken turn manually (allows long thinking pauses) or auto-send after a silence pause.",
  keywords: ["conversation", "turn", "push to talk", "manual", "silence", "pause"],
});

export const VOICE_CONVERSATION_CONFIRM_ENTRY = settingsEntry({
  id: "voice-conversation-confirm-dispatch",
  section: "voice",
  label: "Confirm live voice dispatches",
  description:
    "Require clicking Confirm & Dispatch in the UI before GPT-Live submits a new turn or steering instruction to your coding agent.",
  keywords: ["conversation", "live", "confirm", "dispatch", "delegation", "safety"],
});

export const VOICE_SETTINGS = [
  VOICE_CLOUD_OPT_IN_ENTRY,
  VOICE_STT_PROVIDER_ENTRY,
  VOICE_STT_MODEL_ENTRY,
  VOICE_STT_LANGUAGE_ENTRY,
  VOICE_STT_KEYTERMS_ENTRY,
  VOICE_TTS_PROVIDER_ENTRY,
  VOICE_TTS_MODEL_ENTRY,
  VOICE_TTS_VOICE_ENTRY,
  VOICE_TTS_SPEED_ENTRY,
  VOICE_TTS_SANITIZE_ENTRY,
  VOICE_CONVERSATION_MODE_ENTRY,
  VOICE_CONVERSATION_MODEL_ENTRY,
  VOICE_CONVERSATION_VOICE_ENTRY,
  VOICE_CONVERSATION_TURN_MODE_ENTRY,
  VOICE_CONVERSATION_CONFIRM_ENTRY,
] as const;
