"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  AudioLinesIcon,
  CheckIcon,
  Loader2Icon,
  MicIcon,
  MicOffIcon,
  OctagonXIcon,
  PhoneOffIcon,
  SendIcon,
  ShieldCheckIcon,
  Trash2Icon,
  VolumeXIcon,
  PlayIcon,
  XIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { showToast } from "@/components/ui/toast";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { DictationSession, type DictationStartOptions } from "@/lib/dictation";
import { collectBubbleMarkdown } from "@/components/chat/chatBubbleParts";
import { buildBubbles } from "@/lib/renderItems";
import { randomUUID } from "@/lib/randomUUID";
import { resumeReadAloud, startReadAloud, stopReadAloud, useReadAloudState } from "@/lib/readAloud";
import {
  VoiceLiveClient,
  type VoiceDelegationReceipt,
  type VoiceLiveTranscriptEntry,
  type StartVoiceLiveOptions,
} from "@/lib/voiceLive";
import {
  resolveEffectiveConversation,
  resolveEffectiveStt,
  useLiveVoiceCapabilities,
  useVoicePreferences,
  useVoiceInputReady,
  useVoiceScope,
  type VoiceConversationMode,
} from "@/lib/voicePreferences";
import { useChatStore } from "@/store/chatStore";
import { cn } from "@/lib/utils";

export interface VoiceConversationPanelProps {
  /** Authoritative Omnigent session this conversation is attached to. */
  sessionId: string;
  /** Human-readable session label shown in the panel header. */
  sessionLabel: string;
  /** Whether the attached coding agent is currently executing a turn. */
  isAgentRunning: boolean;
  sendDisabled?: boolean;
  onSendTurn: (text: string, sessionId: string, stableId: string) => string | void;
  /** Explicitly interrupts the running coding agent (never triggered implicitly). */
  onInterruptAgent?: () => void;
  /** Closes the voice panel without killing any running coding work. */
  onClose: () => void;
}

interface DictationTake {
  stop: () => Promise<void>;
  cancel: () => void;
  stopping?: Promise<void>;
}

interface SpeechRecognitionLike {
  continuous: boolean;
  interimResults: boolean;
  lang: string;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: { error?: string }) => void) | null;
  onend: (() => void) | null;
  onspeechstart: (() => void) | null;
  start: () => void;
  stop: () => void;
  abort: () => void;
}

interface SpeechRecognitionEventLike {
  resultIndex: number;
  results: ArrayLike<{
    isFinal: boolean;
    0: { transcript: string };
  }>;
}

function createBrowserSpeechRecognition(): SpeechRecognitionLike | null {
  if (typeof window === "undefined") return null;
  const win = window as unknown as {
    SpeechRecognition?: new () => SpeechRecognitionLike;
    webkitSpeechRecognition?: new () => SpeechRecognitionLike;
  };
  const Ctor = win.SpeechRecognition ?? win.webkitSpeechRecognition;
  if (!Ctor) return null;
  try {
    return new Ctor();
  } catch {
    return null;
  }
}

const SILENCE_COMMIT_MS = 2_400;
const LONG_TURN_NOTICE_S = 15;

/**
 * Session-scoped Voice Conversation dock supporting:
 *
 * - **Turn-based (Cascaded):** STT → existing coding agent → TTS with
 *   editable draft, explicit turn confirmation (or optional pause commit),
 *   long-turn progress, and independent playback stop.
 * - **Live (OpenAI Realtime WebRTC + Sideband):** Full-duplex speech-to-speech
 *   with server-side delegation receipts, explicit dispatch confirmation, and
 *   barge-in/playback stop that never interrupts the coding agent.
 */
export function VoiceConversationPanel({
  sessionId,
  sessionLabel,
  isAgentRunning,
  sendDisabled = false,
  onSendTurn,
  onInterruptAgent,
  onClose,
}: VoiceConversationPanelProps) {
  const serverInfo = useServerInfo();
  const voicePrefs = useVoicePreferences();
  const voiceScope = useVoiceScope();
  const readAloud = useReadAloudState();
  const voiceCaps = useLiveVoiceCapabilities();
  const inputReady = useVoiceInputReady() && serverInfo !== "loading";
  const [modeOverride, setMode] = useState<VoiceConversationMode | undefined>();
  const mode = modeOverride ?? voicePrefs.conversation_mode;
  const effectiveStt = resolveEffectiveStt(voicePrefs, voiceCaps);
  const serverDictationAvailable =
    serverInfo !== "loading" && serverInfo.dictation_available === true;
  const effectiveConv = resolveEffectiveConversation(
    voicePrefs,
    voiceCaps,
    mode,
    serverDictationAvailable,
  );

  // Turn-based (cascaded) state
  const [cascadedListening, setCascadedListening] = useState(false);
  const [cascadedConnecting, setCascadedConnecting] = useState(false);
  const [draftFinals, renderFinals] = useState("");
  const [draftInterim, renderInterim] = useState("");
  const [agentElapsedS, setAgentElapsedS] = useState(0);
  const [submittedId, setSubmittedId] = useState<string | null>(null);
  const queued = useChatStore(
    (s) =>
      submittedId !== null &&
      s.queuedMessages.some((m) => m.conversationId === sessionId && m.stableId === submittedId),
  );
  const voiceResponse = useChatStore((s) =>
    submittedId && s.conversationId === sessionId && s.activeResponse?.inputStableId === submittedId
      ? s.activeResponse
      : null,
  );
  const running = voiceResponse?.state === "streaming" && isAgentRunning;
  const takeRef = useRef<DictationTake | null>(null);
  const generation = useRef(0);
  const connectAbortRef = useRef<AbortController | null>(null);
  const sendingRef = useRef(false);
  const silenceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const draftFinalsRef = useRef("");
  const draftInterimRef = useRef("");
  const sendRef = useRef({ onSendTurn, sessionId, sendDisabled });
  sendRef.current = { onSendTurn, sessionId, sendDisabled };
  const setDraftFinals = useCallback((text: string) => {
    draftFinalsRef.current = text;
    renderFinals(text);
  }, []);
  const setDraftInterim = useCallback((text: string) => {
    draftInterimRef.current = text;
    renderInterim(text);
  }, []);
  const appendFinal = useCallback(
    (text: string) => {
      if (text.trim())
        setDraftFinals([draftFinalsRef.current, text.trim()].filter(Boolean).join(" "));
      setDraftInterim("");
    },
    [setDraftFinals, setDraftInterim],
  );

  // Live (OpenAI Realtime WebRTC + sideband) state
  const [liveState, setLiveState] = useState<"idle" | "connecting" | "active" | "error">("idle");
  const [liveMuted, setLiveMuted] = useState(false);
  const [sidebandConnected, setSidebandConnected] = useState(false);
  const [liveCaptions, setLiveCaptions] = useState<VoiceLiveTranscriptEntry[]>([]);
  const [receipts, setReceipts] = useState<VoiceDelegationReceipt[]>([]);
  const [receiptBusyId, setReceiptBusyId] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const liveClientRef = useRef<VoiceLiveClient | null>(null);

  const clearSilenceTimer = useCallback(() => {
    if (silenceTimerRef.current !== null) {
      clearTimeout(silenceTimerRef.current);
      silenceTimerRef.current = null;
    }
  }, []);

  const abortPendingConnect = useCallback(() => {
    connectAbortRef.current?.abort();
    connectAbortRef.current = null;
  }, []);

  const cancelTake = useCallback(() => {
    generation.current += 1;
    clearSilenceTimer();
    const take = takeRef.current;
    takeRef.current = null;
    take?.cancel();
    setCascadedConnecting(false);
    setCascadedListening(false);
  }, [clearSilenceTimer]);

  const stopCascadedMic = useCallback(async () => {
    clearSilenceTimer();
    const take = takeRef.current;
    if (!take) return true;
    try {
      take.stopping ??= Promise.resolve().then(take.stop);
      await take.stopping;
      return true;
    } catch (error) {
      if (takeRef.current === take)
        setErrorMessage(error instanceof Error ? error.message : "Dictation failed.");
      return false;
    } finally {
      if (takeRef.current === take) {
        takeRef.current = null;
        setCascadedListening(false);
      }
    }
  }, [clearSilenceTimer]);

  const sendCascadedTurn = useCallback(async () => {
    if (sendingRef.current || sendRef.current.sendDisabled) return;
    sendingRef.current = true;
    const version = generation.current;
    const target = sendRef.current.sessionId;
    try {
      if (!(await stopCascadedMic())) return;
      const current = sendRef.current;
      if (generation.current !== version || target !== current.sessionId || current.sendDisabled)
        return;
      const text = [draftFinalsRef.current, draftInterimRef.current]
        .filter(Boolean)
        .join(" ")
        .trim();
      if (!text) return;
      const id = current.onSendTurn(text, target, randomUUID().replace(/-/g, ""));
      if (!id) return;
      setDraftFinals("");
      setDraftInterim("");
      setSubmittedId(id);
      setAgentElapsedS(0);
      stopReadAloud();
    } finally {
      sendingRef.current = false;
    }
  }, [setDraftFinals, setDraftInterim, stopCascadedMic]);

  const scheduleSilenceCommit = useCallback(() => {
    clearSilenceTimer();
    if (voicePrefs.conversation_turn_mode !== "silence" || takeRef.current?.stopping) return;
    silenceTimerRef.current = setTimeout(() => void sendCascadedTurn(), SILENCE_COMMIT_MS);
  }, [clearSilenceTimer, sendCascadedTurn, voicePrefs.conversation_turn_mode]);

  const startCascadedMic = useCallback(async () => {
    if (!inputReady || takeRef.current || sendingRef.current) return;
    setErrorMessage(null);
    if (effectiveStt.blockedReason) {
      setErrorMessage(effectiveStt.blockedReason);
      return;
    }
    stopReadAloud();
    clearSilenceTimer();
    const version = ++generation.current;
    const controller = new AbortController();
    let session: DictationSession | undefined;
    const take: DictationTake = {
      stop: async () => {
        if (!session) throw new Error("Microphone is still connecting.");
        const tail = await session.stop();
        if (takeRef.current === take) appendFinal(tail || draftInterimRef.current);
      },
      cancel: () => {
        controller.abort();
        session?.cancel();
      },
    };
    takeRef.current = take;
    const finish = () => {
      if (takeRef.current !== take) return;
      takeRef.current = null;
      setCascadedListening(false);
      setCascadedConnecting(false);
    };
    const failed = (message: string) => {
      if (takeRef.current !== take) return;
      generation.current += 1;
      clearSilenceTimer();
      finish();
      setErrorMessage(message);
    };
    const onFinal = (text: string) => {
      if (takeRef.current !== take) return;
      appendFinal(text);
      if (text.trim() && !take.stopping) scheduleSilenceCommit();
    };
    const onPartial = (text: string) => {
      if (takeRef.current !== take) return;
      clearSilenceTimer();
      setDraftInterim(text);
    };
    const useBrowser =
      effectiveStt.provider === "browser" ||
      (effectiveStt.provider === "auto" && !serverDictationAvailable);
    if (useBrowser) {
      const rec = createBrowserSpeechRecognition();
      if (!rec) {
        failed(
          "Browser speech recognition is unavailable. Choose a dictation provider in Settings → Voice.",
        );
        return;
      }
      rec.continuous = true;
      rec.interimResults = true;
      if (effectiveStt.language) rec.lang = effectiveStt.language;
      let stopped: (() => void) | undefined;
      take.stop = () =>
        new Promise<void>((resolve) => {
          stopped = resolve;
          rec.stop();
        });
      take.cancel = () => {
        rec.abort();
        stopped?.();
      };
      rec.onspeechstart = () => {
        if (takeRef.current === take) clearSilenceTimer();
      };
      rec.onresult = (event) => {
        if (takeRef.current !== take) return;
        let interim = "";
        for (let i = event.resultIndex; i < event.results.length; i++) {
          const result = event.results[i];
          if (result.isFinal) onFinal(result[0].transcript);
          else interim += result[0].transcript;
        }
        if (interim) onPartial(interim);
      };
      rec.onerror = (event) => {
        failed(`Browser speech recognition failed (${event.error ?? "unknown"}).`);
        stopped?.();
      };
      rec.onend = () => {
        if (takeRef.current === take) {
          appendFinal(draftInterimRef.current);
          finish();
        }
        stopped?.();
      };
      try {
        rec.start();
        setCascadedListening(true);
      } catch (error) {
        failed(error instanceof Error ? error.message : "Could not start browser microphone.");
      }
      return;
    }

    setCascadedConnecting(true);
    const profile = voicePrefs.stt_profile;
    const options: DictationStartOptions | undefined =
      profile !== "custom" && profile
        ? { profile, language: effectiveStt.language }
        : effectiveStt.provider !== "auto"
          ? {
              provider: effectiveStt.provider,
              model: effectiveStt.model,
              language: effectiveStt.language,
            }
          : undefined;
    try {
      session = await DictationSession.start(
        { onPartial, onFinal, onError: failed },
        controller.signal,
        options,
      );
      if (generation.current !== version || takeRef.current !== take) {
        session.cancel();
        return;
      }
      setCascadedListening(true);
    } catch (error) {
      failed(error instanceof Error ? error.message : "Could not start microphone.");
    } finally {
      if (generation.current === version) setCascadedConnecting(false);
    }
  }, [
    appendFinal,
    clearSilenceTimer,
    effectiveStt,
    inputReady,
    scheduleSilenceCommit,
    serverDictationAvailable,
    setDraftInterim,
    voicePrefs.stt_profile,
  ]);

  useEffect(() => {
    if (!running) return;
    const began = Date.now();
    const timer = setInterval(
      () => setAgentElapsedS(Math.floor((Date.now() - began) / 1000)),
      1000,
    );
    return () => clearInterval(timer);
  }, [running, submittedId]);

  useEffect(() => {
    if (mode !== "cascaded" || !voiceResponse || voiceResponse.state === "streaming") return;
    setSubmittedId(null);
    const state = useChatStore.getState();
    const id = voiceResponse.responseId;
    if (
      state.conversationId !== sessionId ||
      !id ||
      voiceResponse.state !== "completed" ||
      state.interruptedResponseIds.includes(id)
    )
      return;
    const bubbles = buildBubbles(
      state.blocks,
      state.activeResponse,
      undefined,
      state.interruptedResponseIds,
    );
    for (let i = bubbles.length - 1; i >= 0; i--) {
      const bubble = bubbles[i];
      if (bubble.kind !== "assistant" || bubble.responseId !== id) continue;
      const text = collectBubbleMarkdown(bubble.items);
      if (!text) continue;
      void startReadAloud(`${sessionId}:${bubble.stableId}`, text, voiceScope).then((result) => {
        if (result.error) setErrorMessage(result.error);
      });
      break;
    }
  }, [voiceResponse, mode, sessionId, voiceScope]);

  // Start / stop OpenAI Realtime WebRTC + sideband connection.
  const stopLiveConnection = useCallback(async () => {
    abortPendingConnect();
    const client = liveClientRef.current;
    liveClientRef.current = null;
    if (client) {
      await client.close();
    }
    setLiveState("idle");
    setLiveMuted(false);
    setSidebandConnected(false);
  }, [abortPendingConnect]);

  const startLiveConnection = useCallback(async () => {
    if (!inputReady || liveState === "active" || connectAbortRef.current) return;
    setErrorMessage(null);
    const liveSelection = resolveEffectiveConversation(voicePrefs, voiceCaps, "live");
    if (liveSelection.blockedReason) {
      setErrorMessage(liveSelection.blockedReason);
      showToast(liveSelection.blockedReason);
      return;
    }
    stopReadAloud();
    setLiveState("connecting");
    const controller = new AbortController();
    connectAbortRef.current = controller;
    try {
      const options: StartVoiceLiveOptions = {
        targetSessionId: sessionId,
        model: liveSelection.model,
        voice: liveSelection.voice,
        profile: liveSelection.profile,
        onSession: (client) => {
          liveClientRef.current = client;
        },
        signal: controller.signal,
        callbacks: {
          onSnapshot: (snap) => {
            setSidebandConnected(snap.sideband_connected);
            setLiveCaptions(snap.transcript);
            setReceipts(snap.receipts);
          },
          onTranscript: (entry) => {
            setLiveCaptions((prev) => {
              const idx = prev.findIndex((item) => item.entry_id === entry.entry_id);
              if (idx >= 0) {
                const updated = [...prev];
                updated[idx] = entry;
                return updated.slice(-16);
              }
              return [...prev, entry].slice(-16);
            });
          },
          onReceipt: (receipt) => {
            setReceipts((prev) => {
              const idx = prev.findIndex((r) => r.receipt_id === receipt.receipt_id);
              if (idx >= 0) {
                const updated = [...prev];
                updated[idx] = receipt;
                return updated;
              }
              return [receipt, ...prev];
            });
          },
          onConnectionState: (st) => {
            if (typeof st.sideband_connected === "boolean") {
              setSidebandConnected(st.sideband_connected);
            }
            if (st.state === "unavailable") liveClientRef.current = null;
            if (st.state === "disconnected" || st.state === "unavailable") {
              setLiveState("idle");
              setLiveMuted(false);
            }
          },
          onError: (msg) => {
            setErrorMessage(msg);
            showToast(msg);
          },
        },
      };
      let client = liveClientRef.current;
      if (client) await client.connect(options);
      else client = await VoiceLiveClient.start(options);
      if (controller.signal.aborted) {
        await client.close();
        return;
      }
      liveClientRef.current = client;
      setLiveState("active");
    } catch (err) {
      if (controller.signal.aborted) {
        setLiveState("idle");
        return;
      }
      const msg = err instanceof Error ? err.message : "Could not connect OpenAI Realtime session.";
      setLiveState("error");
      setErrorMessage(msg);
      showToast(msg);
    } finally {
      if (connectAbortRef.current === controller) {
        connectAbortRef.current = null;
      }
    }
  }, [inputReady, liveState, sessionId, voiceCaps, voicePrefs]);

  const handleConfirmReceipt = useCallback(async (receiptId: string) => {
    const client = liveClientRef.current;
    if (!client) return;
    setReceiptBusyId(receiptId);
    try {
      const updated = await client.confirmReceipt(receiptId);
      if (updated) {
        setReceipts((prev) => prev.map((r) => (r.receipt_id === updated.receipt_id ? updated : r)));
      }
    } catch (err) {
      showToast(err instanceof Error ? err.message : "Failed to confirm dispatch.");
    } finally {
      setReceiptBusyId(null);
    }
  }, []);

  const handleCancelReceipt = useCallback(async (receiptId: string) => {
    const client = liveClientRef.current;
    if (!client) return;
    setReceiptBusyId(receiptId);
    try {
      const updated = await client.cancelReceipt(receiptId);
      if (updated) {
        setReceipts((prev) => prev.map((r) => (r.receipt_id === updated.receipt_id ? updated : r)));
      }
    } catch (err) {
      showToast(err instanceof Error ? err.message : "Failed to cancel dispatch.");
    } finally {
      setReceiptBusyId(null);
    }
  }, []);

  const handleEndConversation = useCallback(() => {
    clearSilenceTimer();
    abortPendingConnect();
    cancelTake();
    stopReadAloud();
    void stopLiveConnection();
    onClose();
  }, [abortPendingConnect, cancelTake, clearSilenceTimer, onClose, stopLiveConnection]);

  // Teardown local audio & sideband on unmount or session switch without touching the agent.
  useEffect(() => {
    return () => {
      clearSilenceTimer();
      connectAbortRef.current?.abort();
      connectAbortRef.current = null;
      cancelTake();
      stopReadAloud();
      const client = liveClientRef.current;
      liveClientRef.current = null;
      if (client) void client.close();
    };
  }, [cancelTake, clearSilenceTimer, sessionId]);

  const switchMode = useCallback(
    (nextMode: VoiceConversationMode) => {
      if (nextMode === mode) return;
      setErrorMessage(null);
      clearSilenceTimer();
      abortPendingConnect();
      cancelTake();
      setSubmittedId(null);
      stopReadAloud();
      if (liveClientRef.current) {
        void stopLiveConnection();
      }
      setMode(nextMode);
    },
    [abortPendingConnect, cancelTake, clearSilenceTimer, mode, stopLiveConnection],
  );

  const combinedDraft = [draftFinals, draftInterim].filter(Boolean).join(" ").trim();
  const isPlayingTts = readAloud.phase !== "idle";
  const pendingReceipts = receipts.filter((r) => r.status === "pending_confirmation");

  return (
    <div
      data-testid="voice-conversation-panel"
      className="mb-2 rounded-xl border border-border bg-card/95 p-3 shadow-sm"
    >
      {/* Header: mode switch + target session + privacy notice + End conversation */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-foreground">
            <AudioLinesIcon className="size-3.5 text-primary" />
            Voice conversation
          </span>
          <div
            className="inline-flex rounded-md border border-border bg-muted/40 p-0.5 text-xs"
            role="tablist"
            aria-label="Voice conversation mode"
          >
            <button
              type="button"
              role="tab"
              aria-selected={mode === "cascaded"}
              data-testid="voice-mode-cascaded"
              onClick={() => switchMode("cascaded")}
              className={cn(
                "rounded px-2 py-0.5 transition-colors",
                mode === "cascaded"
                  ? "bg-background font-medium text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              Turn-based
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "live"}
              data-testid="voice-mode-live"
              onClick={() => switchMode("live")}
              className={cn(
                "rounded px-2 py-0.5 transition-colors",
                mode === "live"
                  ? "bg-background font-medium text-foreground shadow-xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              Live (OpenAI Realtime)
            </button>
          </div>
          <span className="text-xs text-muted-foreground">
            Target: <strong className="font-medium text-foreground">{sessionLabel}</strong>
          </span>
        </div>

        <Button
          type="button"
          size="sm"
          variant="ghost"
          onClick={handleEndConversation}
          data-testid="voice-end-conversation"
          className="h-7 px-2 text-xs text-muted-foreground hover:text-foreground"
        >
          <PhoneOffIcon className="mr-1 size-3.5" />
          End conversation
        </Button>
      </div>

      {/* Provider & privacy disclosure */}
      <p className="mt-1.5 text-[11px] text-muted-foreground" data-testid="voice-privacy-notice">
        {effectiveConv.label} · Destination: {effectiveConv.dataDestination}. Ending or muting voice
        never stops running agent tasks.
      </p>

      {errorMessage && (
        <p className="mt-2 rounded-md bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive">
          {errorMessage}
        </p>
      )}

      {/* Turn-based (Cascaded) Body */}
      {mode === "cascaded" && (
        <div className="mt-2.5 space-y-2" data-testid="voice-cascaded-body">
          <div className="rounded-lg border border-border/70 bg-muted/20 px-2.5 py-2 text-xs">
            {combinedDraft ? (
              <div className="space-y-1">
                <textarea
                  aria-label="Spoken turn draft"
                  data-testid="voice-cascaded-draft"
                  rows={2}
                  value={draftFinals}
                  onChange={(e) => {
                    clearSilenceTimer();
                    setDraftFinals(e.target.value);
                  }}
                  className="w-full resize-y bg-transparent text-xs text-foreground outline-none"
                />
                {draftInterim && (
                  <p className="text-muted-foreground" data-testid="voice-cascaded-interim">
                    {draftInterim}
                  </p>
                )}
              </div>
            ) : queued ? (
              <p className="text-muted-foreground">Voice turn queued</p>
            ) : running ? (
              <p className="flex items-center gap-1.5 text-muted-foreground">
                <Loader2Icon className="size-3.5 animate-spin" />
                Agent is working ({agentElapsedS}s)
                {agentElapsedS >= LONG_TURN_NOTICE_S
                  ? " — still running; you can keep waiting or interrupt explicitly."
                  : "…"}
              </p>
            ) : (
              <p className="text-muted-foreground">
                {cascadedListening
                  ? "Listening… speak naturally; pause to think, then confirm & send."
                  : "Tap Start speaking to dictate a turn for this agent."}
              </p>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              size="sm"
              variant={cascadedListening ? "secondary" : "default"}
              disabled={cascadedConnecting || !inputReady}
              onClick={() => (cascadedListening ? void stopCascadedMic() : void startCascadedMic())}
              data-testid="voice-cascaded-mic-toggle"
            >
              {cascadedConnecting ? (
                <Loader2Icon className="mr-1.5 size-3.5 animate-spin" />
              ) : cascadedListening ? (
                <MicOffIcon className="mr-1.5 size-3.5" />
              ) : (
                <MicIcon className="mr-1.5 size-3.5" />
              )}
              {cascadedListening ? "Stop listening" : "Start speaking"}
            </Button>

            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={!combinedDraft || sendDisabled || cascadedConnecting}
              onClick={() => void sendCascadedTurn()}
              data-testid="voice-cascaded-send"
            >
              <SendIcon className="mr-1.5 size-3.5" />
              Confirm & send
            </Button>

            {combinedDraft && (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => {
                  clearSilenceTimer();
                  setDraftFinals("");
                  setDraftInterim("");
                }}
                data-testid="voice-cascaded-clear"
              >
                <Trash2Icon className="mr-1.5 size-3.5" />
                Clear
              </Button>
            )}

            {readAloud.phase === "ready" && readAloud.activeId && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => {
                  if (readAloud.activeId)
                    void resumeReadAloud(readAloud.activeId).then((result) => {
                      if (result.error) setErrorMessage(result.error);
                    });
                }}
              >
                <PlayIcon className="mr-1.5 size-3.5" />
                Play reply
              </Button>
            )}
            {isPlayingTts && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => stopReadAloud()}
                data-testid="voice-stop-playback"
              >
                <VolumeXIcon className="mr-1.5 size-3.5" />
                Stop playback
              </Button>
            )}

            {isAgentRunning && onInterruptAgent && (
              <Button
                type="button"
                size="sm"
                variant="destructive"
                onClick={onInterruptAgent}
                data-testid="voice-interrupt-agent"
              >
                <OctagonXIcon className="mr-1.5 size-3.5" />
                Interrupt agent
              </Button>
            )}
          </div>
        </div>
      )}

      {/* Live (OpenAI Realtime WebRTC + Sideband) Body */}
      {mode === "live" && (
        <div className="mt-2.5 space-y-2.5" data-testid="voice-live-body">
          {/* Live captions */}
          <div
            className="max-h-32 space-y-1 overflow-y-auto rounded-lg border border-border/70 bg-muted/20 px-2.5 py-2 text-xs"
            data-testid="voice-live-captions"
          >
            {liveCaptions.length === 0 ? (
              <p className="text-muted-foreground">
                {liveState === "active"
                  ? `Connected${sidebandConnected ? " · sideband delegation ready" : ""}. Speak naturally to discuss status or delegate work.`
                  : liveState === "connecting"
                    ? "Negotiating WebRTC media and server sideband…"
                    : "Click Connect live voice to start a full-duplex OpenAI Realtime session attached to this agent."}
              </p>
            ) : (
              liveCaptions.map((entry) => (
                <p key={entry.entry_id} className="leading-relaxed">
                  <span className="font-medium text-foreground">
                    {entry.role === "user" ? "You: " : "Voice: "}
                  </span>
                  <span className={cn(!entry.final && "text-muted-foreground")}>{entry.text}</span>
                </p>
              ))
            )}
          </div>

          {/* Pending delegation confirmation cards (full verbatim instruction visible) */}
          {pendingReceipts.map((receipt) => (
            <div
              key={receipt.receipt_id}
              data-testid={`voice-receipt-confirm-${receipt.receipt_id}`}
              className="flex flex-wrap items-start justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-2 text-xs"
            >
              <div className="min-w-0 flex-1">
                <p className="flex items-center gap-1 font-medium text-foreground">
                  <ShieldCheckIcon className="size-3.5 text-amber-600 dark:text-amber-400" />
                  Confirm dispatch to {sessionLabel}
                </p>
                <pre
                  data-testid={`voice-receipt-instruction-${receipt.receipt_id}`}
                  className="mt-1 max-h-32 overflow-y-auto whitespace-pre-wrap break-words rounded bg-background/60 p-1.5 font-sans text-xs text-foreground"
                >
                  {receipt.instruction}
                </pre>
              </div>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  size="sm"
                  disabled={!receipt.instruction?.trim() || receiptBusyId === receipt.receipt_id}
                  onClick={() => void handleConfirmReceipt(receipt.receipt_id)}
                  data-testid={`voice-receipt-approve-${receipt.receipt_id}`}
                >
                  <CheckIcon className="mr-1 size-3.5" />
                  Confirm & dispatch
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  disabled={receiptBusyId === receipt.receipt_id}
                  onClick={() => void handleCancelReceipt(receipt.receipt_id)}
                  data-testid={`voice-receipt-cancel-${receipt.receipt_id}`}
                >
                  <XIcon className="mr-1 size-3.5" />
                  Cancel
                </Button>
              </div>
            </div>
          ))}

          {/* Recent receipt status pills */}
          {receipts.filter((r) => r.status !== "pending_confirmation").length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {receipts
                .filter((r) => r.status !== "pending_confirmation")
                .slice(0, 3)
                .map((r) => (
                  <span
                    key={r.receipt_id}
                    className="inline-flex items-center gap-1 rounded-full border border-border bg-muted/40 px-2 py-0.5 text-[11px] text-muted-foreground"
                  >
                    {r.status}: {r.message_preview.slice(0, 48)}
                  </span>
                ))}
            </div>
          )}

          {/* Distinct live controls */}
          <div className="flex flex-wrap items-center gap-2">
            {liveState !== "active" ? (
              <Button
                type="button"
                size="sm"
                disabled={liveState === "connecting" || !inputReady}
                onClick={() => void startLiveConnection()}
                data-testid="voice-live-connect"
              >
                {liveState === "connecting" ? (
                  <Loader2Icon className="mr-1.5 size-3.5 animate-spin" />
                ) : (
                  <AudioLinesIcon className="mr-1.5 size-3.5" />
                )}
                {liveState === "connecting" ? "Connecting…" : "Connect live voice"}
              </Button>
            ) : (
              <>
                <Button
                  type="button"
                  size="sm"
                  variant={liveMuted ? "secondary" : "default"}
                  onClick={() => {
                    const nextMuted = !liveMuted;
                    setLiveMuted(nextMuted);
                    liveClientRef.current?.setMuted(nextMuted);
                  }}
                  data-testid="voice-live-mute"
                >
                  {liveMuted ? (
                    <MicOffIcon className="mr-1.5 size-3.5" />
                  ) : (
                    <MicIcon className="mr-1.5 size-3.5" />
                  )}
                  {liveMuted ? "Unmute mic" : "Mute mic"}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => liveClientRef.current?.interruptPlayback()}
                  data-testid="voice-live-stop-playback"
                >
                  <VolumeXIcon className="mr-1.5 size-3.5" />
                  Stop playback
                </Button>
              </>
            )}

            {isAgentRunning && onInterruptAgent && (
              <Button
                type="button"
                size="sm"
                variant="destructive"
                onClick={onInterruptAgent}
                data-testid="voice-interrupt-agent"
              >
                <OctagonXIcon className="mr-1.5 size-3.5" />
                Interrupt agent
              </Button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
