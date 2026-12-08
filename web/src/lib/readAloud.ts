/**
 * Independent Read-Aloud playback controller.
 *
 * Plays a completed assistant reply using either the browser's Web Speech
 * synthesis or the server's streaming TTS endpoint (``POST /v1/voice/tts``
 * backed by OpenAI or ElevenLabs). Never triggers a model turn or agent action.
 *
 * Singleton coordinator: starting playback on a new message stops any previous
 * playback immediately so two replies never talk over each other.
 */

import { useSyncExternalStore } from "react";
import type { VoiceCapabilities } from "./capabilities";
import { showToast } from "@/components/ui/toast";
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";
import {
  resolveEffectiveTts,
  sanitizeTextForSpeech,
  type VoicePreferences,
} from "./voicePreferences";

export type ReadAloudPhase = "idle" | "loading" | "playing";

export interface ReadAloudState {
  activeId: string | null;
  phase: ReadAloudPhase;
  provider: string | null;
  error: string | null;
}

const IDLE_STATE: ReadAloudState = {
  activeId: null,
  phase: "idle",
  provider: null,
  error: null,
};

let state: ReadAloudState = IDLE_STATE;
let activeAbort: AbortController | null = null;
let activeAudio: HTMLAudioElement | null = null;
let activeObjectUrl: string | null = null;
let playbackSeq = 0;

const listeners = new Set<() => void>();

function setState(next: ReadAloudState): void {
  state = next;
  for (const listener of listeners) listener();
}

export function getReadAloudState(): ReadAloudState {
  return state;
}

export function subscribeReadAloud(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useReadAloudState(): ReadAloudState {
  return useSyncExternalStore(subscribeReadAloud, getReadAloudState, () => IDLE_STATE);
}

export function supportsBrowserSpeechSynthesis(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.speechSynthesis !== "undefined" &&
    typeof window.SpeechSynthesisUtterance !== "undefined"
  );
}

function cleanupResources(): void {
  if (activeAbort !== null) {
    activeAbort.abort();
    activeAbort = null;
  }
  if (activeAudio !== null) {
    try {
      activeAudio.onended = null;
      activeAudio.onerror = null;
      activeAudio.pause();
      activeAudio.src = "";
    } catch {
      // Ignore teardown errors on partially constructed audio elements.
    }
    activeAudio = null;
  }
  if (activeObjectUrl !== null) {
    try {
      URL.revokeObjectURL(activeObjectUrl);
    } catch {
      // Ignore revoke errors in test environments.
    }
    activeObjectUrl = null;
  }
  if (supportsBrowserSpeechSynthesis()) {
    try {
      window.speechSynthesis.cancel();
    } catch {
      // Ignore browser synthesis cancel quirks.
    }
  }
}

/** Immediately silence any active read-aloud playback. */
export function stopReadAloud(id?: string): void {
  if (id !== undefined && state.activeId !== id) return;
  playbackSeq += 1;
  cleanupResources();
  setState(IDLE_STATE);
}

function nextMediaEvent(target: EventTarget, event: string, signal: AbortSignal): Promise<void> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      target.removeEventListener(event, onReady);
      target.removeEventListener("error", onError);
      signal.removeEventListener("abort", onAbort);
    };
    const onReady = () => {
      cleanup();
      resolve();
    };
    const onError = () => {
      cleanup();
      reject(new Error("Audio playback failed."));
    };
    const onAbort = () => {
      cleanup();
      reject(signal.reason);
    };
    target.addEventListener(event, onReady);
    target.addEventListener("error", onError);
    signal.addEventListener("abort", onAbort);
  });
}

async function appendAudioStream(
  source: MediaSource,
  body: ReadableStream<Uint8Array>,
  mime: string,
  signal: AbortSignal,
): Promise<void> {
  if (source.readyState !== "open") await nextMediaEvent(source, "sourceopen", signal);
  const buffer = source.addSourceBuffer(mime);
  await body.pipeTo(
    new WritableStream<Uint8Array>({
      async write(chunk) {
        buffer.appendBuffer(new Uint8Array(chunk));
        await nextMediaEvent(buffer, "updateend", signal);
      },
    }),
    { signal },
  );
  source.endOfStream();
}

/**
 * Start reading *text* aloud under *id*, stopping any prior playback first.
 * Returns an error message when blocked or failed so callers can surface a toast.
 */
export async function startReadAloud(
  id: string,
  text: string,
  prefs: VoicePreferences,
  caps: VoiceCapabilities | null | undefined,
): Promise<{ ok: boolean; error?: string }> {
  const selection = resolveEffectiveTts(prefs, caps);
  if (selection.blockedReason) {
    stopReadAloud();
    setState({ activeId: null, phase: "idle", provider: null, error: selection.blockedReason });
    return { ok: false, error: selection.blockedReason };
  }

  const speech = sanitizeTextForSpeech(text);
  if (!speech.text) {
    const msg = "Nothing speakable in this message.";
    stopReadAloud();
    setState({ activeId: null, phase: "idle", provider: null, error: msg });
    return { ok: false, error: msg };
  }

  stopReadAloud();
  const seq = ++playbackSeq;

  if (selection.provider === "browser") {
    if (!supportsBrowserSpeechSynthesis()) {
      const msg = "Browser speech synthesis is unavailable on this device.";
      setState({ activeId: null, phase: "idle", provider: null, error: msg });
      return { ok: false, error: msg };
    }
    const language = (prefs.stt_language ?? navigator.language).toLowerCase();
    const localVoices = window.speechSynthesis.getVoices().filter((voice) => voice.localService);
    const voice =
      localVoices.find((v) => v.lang.toLowerCase() === language) ??
      localVoices.find((v) => v.lang.toLowerCase().split("-")[0] === language.split("-")[0]);
    if (!voice) {
      const error = "Local browser speech is unavailable for this language.";
      setState({ ...IDLE_STATE, error });
      return { ok: false, error };
    }
    const utterance = new window.SpeechSynthesisUtterance(speech.text);
    utterance.voice = voice;
    utterance.lang = voice.lang;
    utterance.rate = selection.speed;
    utterance.onend = () => {
      if (playbackSeq === seq) setState(IDLE_STATE);
    };
    utterance.onerror = () => {
      if (playbackSeq === seq) {
        setState({
          activeId: null,
          phase: "idle",
          provider: null,
          error: "Browser speech playback failed.",
        });
      }
    };
    setState({ activeId: id, phase: "playing", provider: "browser", error: null });
    window.speechSynthesis.speak(utterance);
    if (speech.truncated) showToast("Playing first 4,096 characters");
    return { ok: true };
  }

  // Server-backed TTS (OpenAI / ElevenLabs / authorized server provider).
  const controller = new AbortController();
  activeAbort = controller;
  setState({ activeId: id, phase: "loading", provider: selection.provider, error: null });

  try {
    const namedProfile =
      prefs.profile !== "custom" && caps?.profiles.some((p) => p.id === prefs.profile);
    const options = namedProfile
      ? { profile: prefs.profile, provider: selection.provider }
      : {
          provider: selection.provider,
          model: selection.model,
          voice: selection.voice,
          speed: selection.speed,
        };
    const res = await authenticatedFetch("/v1/voice/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: speech.requestText, ...options }),
      signal: controller.signal,
    });
    if (playbackSeq !== seq) return { ok: false };
    if (!res.ok) throw await apiErrorFromResponse(res);

    const mime = res.headers.get("Content-Type")?.split(";")[0].trim() || "audio/mpeg";
    const source =
      res.body && typeof MediaSource !== "undefined" && MediaSource.isTypeSupported(mime)
        ? new MediaSource()
        : null;
    const media = source ?? (await res.blob());
    if (playbackSeq !== seq) return { ok: false };

    const url = URL.createObjectURL(media);
    activeObjectUrl = url;
    const audio = new Audio(url);
    activeAudio = audio;
    audio.onended = () => {
      if (playbackSeq === seq) stopReadAloud(id);
    };
    audio.onerror = () => {
      if (playbackSeq === seq) {
        stopReadAloud(id);
        const error = "Audio playback failed.";
        setState({ ...IDLE_STATE, error });
        showToast(error);
      }
    };
    const playing = audio.play().then(() => {
      if (playbackSeq !== seq) return;
      setState({ activeId: id, phase: "playing", provider: selection.provider, error: null });
      if (speech.truncated || res.headers.get("X-Omnigent-TTS-Truncated") === "true") {
        showToast("Playing first 4,096 characters");
      }
    });
    await Promise.all([
      playing,
      source && res.body && appendAudioStream(source, res.body, mime, controller.signal),
    ]);
    return { ok: true };
  } catch (err) {
    if (playbackSeq !== seq || (err instanceof DOMException && err.name === "AbortError")) {
      return { ok: false };
    }
    const msg = err instanceof Error ? err.message : "Read aloud failed.";
    cleanupResources();
    setState({ activeId: null, phase: "idle", provider: null, error: msg });
    return { ok: false, error: msg };
  }
}
