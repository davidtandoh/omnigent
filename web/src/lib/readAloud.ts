/**
 * Independent Read-Aloud playback controller (Slice 2).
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
import { hostFetch } from "./host";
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
export function stopReadAloud(): void {
  playbackSeq += 1;
  cleanupResources();
  setState(IDLE_STATE);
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

  const spokenPreview = sanitizeTextForSpeech(text, selection.sanitizeMode);
  if (!spokenPreview) {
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
    const utterance = new window.SpeechSynthesisUtterance(spokenPreview);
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
    return { ok: true };
  }

  // Server-backed TTS (OpenAI / ElevenLabs / authorized server provider).
  const controller = new AbortController();
  activeAbort = controller;
  setState({ activeId: id, phase: "loading", provider: selection.provider, error: null });

  try {
    const res = await hostFetch(
      "/v1/voice/tts",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          provider: selection.provider,
          model: selection.model,
          voice: selection.voice,
          speed: selection.speed,
          sanitize_mode: selection.sanitizeMode,
        }),
        signal: controller.signal,
      },
      { hostless: true },
    );

    if (playbackSeq !== seq) return { ok: false };

    if (!res.ok) {
      let detail = `Speech synthesis failed (${res.status})`;
      try {
        const body = (await res.json()) as { detail?: unknown };
        if (typeof body.detail === "string" && body.detail.trim()) detail = body.detail;
      } catch {
        // Non-JSON error body.
      }
      cleanupResources();
      setState({ activeId: null, phase: "idle", provider: null, error: detail });
      return { ok: false, error: detail };
    }

    const blob = await res.blob();
    if (playbackSeq !== seq) return { ok: false };

    const url = URL.createObjectURL(blob);
    activeObjectUrl = url;
    const audio = new Audio(url);
    activeAudio = audio;
    audio.onended = () => {
      if (playbackSeq === seq) {
        cleanupResources();
        setState(IDLE_STATE);
      }
    };
    audio.onerror = () => {
      if (playbackSeq === seq) {
        cleanupResources();
        setState({
          activeId: null,
          phase: "idle",
          provider: null,
          error: "Audio playback failed.",
        });
      }
    };
    setState({ activeId: id, phase: "playing", provider: selection.provider, error: null });
    await audio.play();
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
