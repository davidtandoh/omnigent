"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
  XIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { showToast } from "@/components/ui/toast";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { DictationSession, type DictationStartOptions } from "@/lib/dictation";
import { startReadAloud, stopReadAloud, useReadAloudState } from "@/lib/readAloud";
import {
  VoiceLiveClient,
  type VoiceDelegationReceipt,
  type VoiceLiveTranscriptEntry,
} from "@/lib/voiceLive";
import {
  resolveEffectiveConversation,
  resolveEffectiveStt,
  useLiveVoiceCapabilities,
  useVoicePreferences,
  useVoiceScope,
  type VoiceConversationMode,
} from "@/lib/voicePreferences";
import { useChatStore } from "@/store/chatStore";
import { cn } from "@/lib/utils";

export interface LatestAssistantReply {
  id: string;
  text: string;
}

export interface VoiceConversationPanelProps {
  /** Authoritative Omnigent session this conversation is attached to. */
  sessionId: string;
  /** Human-readable session label shown in the panel header. */
  sessionLabel: string;
  /** Whether the attached coding agent is currently executing a turn. */
  isAgentRunning: boolean;
  /** Most recent completed assistant reply (optional; derived from chatStore when omitted). */
  latestAssistantReply?: LatestAssistantReply | null;
  /** Submits one normal user turn through Omnigent's existing session send path. */
  onSendTurn: (text: string) => void;
  /** Explicitly interrupts the running coding agent (never triggered implicitly). */
  onInterruptAgent?: () => void;
  /** Closes the voice panel without killing any running coding work. */
  onClose: () => void;
}

interface SpeechRecognitionLike {
  continuous: boolean;
  interimResults: boolean;
  lang: string;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: { error?: string }) => void) | null;
  onend: (() => void) | null;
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
 * - **Live (GPT-Live WebRTC + Sideband):** Full-duplex speech-to-speech
 *   with server-side delegation receipts, explicit dispatch confirmation, and
 *   barge-in/playback stop that never interrupts the coding agent.
 */
export function VoiceConversationPanel({
  sessionId,
  sessionLabel,
  isAgentRunning,
  latestAssistantReply,
  onSendTurn,
  onInterruptAgent,
  onClose,
}: VoiceConversationPanelProps) {
  const serverInfo = useServerInfo();
  const voicePrefs = useVoicePreferences();
  const voiceScope = useVoiceScope();
  const readAloud = useReadAloudState();
  const voiceCaps = useLiveVoiceCapabilities();
  const storeBlocks = useChatStore((s) =>
    latestAssistantReply === undefined && s.status !== "streaming" ? s.blocks : null,
  );
  const resolvedLatestReply = useMemo<LatestAssistantReply | null>(() => {
    if (latestAssistantReply !== undefined) return latestAssistantReply;
    if (!storeBlocks) return null;
    for (let i = storeBlocks.length - 1; i >= 0; i -= 1) {
      const block = storeBlocks[i];
      if (block.type === "text_done" && block.fullText.trim()) {
        return {
          id: block.ctx.itemId ?? block.ctx.responseId ?? `block-${i}`,
          text: block.fullText,
        };
      }
    }
    return null;
  }, [latestAssistantReply, storeBlocks]);

  const [mode, setMode] = useState<VoiceConversationMode>(voicePrefs.conversation_mode);
  const effectiveConv = resolveEffectiveConversation(voicePrefs, voiceCaps, mode);
  const effectiveStt = resolveEffectiveStt(voicePrefs, voiceCaps);
  const serverDictationAvailable =
    serverInfo !== "loading" && serverInfo.dictation_available === true;

  // Turn-based (cascaded) state
  const [cascadedListening, setCascadedListening] = useState(false);
  const [cascadedConnecting, setCascadedConnecting] = useState(false);
  const [draftFinals, setDraftFinals] = useState("");
  const [draftInterim, setDraftInterim] = useState("");
  const [agentElapsedS, setAgentElapsedS] = useState(0);
  const [waitingForReply, setWaitingForReply] = useState(false);
  const dictationRef = useRef<DictationSession | null>(null);
  const browserRecRef = useRef<SpeechRecognitionLike | null>(null);
  const connectAbortRef = useRef<AbortController | null>(null);
  const sendingRef = useRef(false);
  const silenceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastSpokenReplyIdRef = useRef<string | null>(resolvedLatestReply?.id ?? null);
  const draftFinalsRef = useRef("");
  const draftInterimRef = useRef("");
  draftFinalsRef.current = draftFinals;
  draftInterimRef.current = draftInterim;

  // Live (GPT-Live WebRTC + sideband) state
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

  const stopCascadedMic = useCallback(
    async (appendToDraft = true) => {
      clearSilenceTimer();
      abortPendingConnect();
      if (browserRecRef.current) {
        const rec = browserRecRef.current;
        browserRecRef.current = null;
        try {
          rec.stop();
        } catch {
          // Ignore stop errors.
        }
        setCascadedListening(false);
        const interim = draftInterimRef.current.trim();
        if (appendToDraft && interim) {
          setDraftFinals((prev) => (prev ? `${prev} ${interim}` : interim));
          setDraftInterim("");
        }
        return interim;
      }
      const active = dictationRef.current;
      dictationRef.current = null;
      if (!active) {
        setCascadedListening(false);
        return "";
      }
      const tail = (await active.stop()).trim();
      setCascadedListening(false);
      if (appendToDraft && tail) {
        setDraftFinals((prev) => (prev ? `${prev} ${tail}` : tail));
        setDraftInterim("");
      }
      return tail;
    },
    [abortPendingConnect, clearSilenceTimer],
  );

  const sendCascadedTurn = useCallback(async () => {
    if (sendingRef.current) return;
    sendingRef.current = true;
    try {
      clearSilenceTimer();
      const baseFinals = draftFinalsRef.current.trim();
      const baseInterim = draftInterimRef.current.trim();
      let tail = "";
      if (dictationRef.current || browserRecRef.current) {
        tail = await stopCascadedMic(false);
      }
      const combined = [baseFinals, tail || baseInterim]
        .map((s) => s.trim())
        .filter(Boolean)
        .join(" ")
        .trim();
      if (!combined) return;
      setDraftFinals("");
      setDraftInterim("");
      setWaitingForReply(true);
      setAgentElapsedS(0);
      stopReadAloud();
      onSendTurn(combined);
    } finally {
      sendingRef.current = false;
    }
  }, [clearSilenceTimer, onSendTurn, stopCascadedMic]);

  const scheduleSilenceCommit = useCallback(() => {
    clearSilenceTimer();
    if (voicePrefs.conversation_turn_mode !== "silence") return;
    silenceTimerRef.current = setTimeout(() => {
      void sendCascadedTurn();
    }, SILENCE_COMMIT_MS);
  }, [clearSilenceTimer, sendCascadedTurn, voicePrefs.conversation_turn_mode]);

  const startCascadedMic = useCallback(async () => {
    if (dictationRef.current || browserRecRef.current || cascadedConnecting) return;
    setErrorMessage(null);
    if (effectiveStt.blockedReason) {
      setErrorMessage(effectiveStt.blockedReason);
      showToast(effectiveStt.blockedReason);
      return;
    }
    stopReadAloud();

    const useBrowserSpeech =
      effectiveStt.provider === "browser" ||
      (effectiveStt.provider === "auto" && !serverDictationAvailable);

    if (useBrowserSpeech) {
      const rec = createBrowserSpeechRecognition();
      if (!rec) {
        const msg =
          "Browser speech recognition is unavailable here. Choose a server or cloud STT provider in Settings → Voice.";
        setErrorMessage(msg);
        showToast(msg);
        return;
      }
      rec.continuous = true;
      rec.interimResults = true;
      if (effectiveStt.language) rec.lang = effectiveStt.language;
      rec.onresult = (event) => {
        let interim = "";
        const finals: string[] = [];
        for (let i = event.resultIndex; i < event.results.length; i += 1) {
          const item = event.results[i];
          const text = item[0]?.transcript ?? "";
          if (item.isFinal) {
            if (text.trim()) finals.push(text.trim());
          } else {
            interim += text;
          }
        }
        if (finals.length > 0) {
          const joined = finals.join(" ");
          setDraftFinals((prev) => (prev ? `${prev} ${joined}` : joined));
          setDraftInterim("");
          scheduleSilenceCommit();
        } else {
          setDraftInterim(interim);
          if (interim.trim()) scheduleSilenceCommit();
        }
      };
      rec.onerror = (event) => {
        browserRecRef.current = null;
        setCascadedListening(false);
        const msg = `Browser speech recognition failed (${event.error ?? "unknown"}).`;
        setErrorMessage(msg);
        showToast(msg);
      };
      rec.onend = () => {
        if (browserRecRef.current === rec) {
          browserRecRef.current = null;
          setCascadedListening(false);
        }
      };
      browserRecRef.current = rec;
      try {
        rec.start();
        setCascadedListening(true);
      } catch (err) {
        browserRecRef.current = null;
        const msg = err instanceof Error ? err.message : "Could not start browser microphone.";
        setErrorMessage(msg);
        showToast(msg);
      }
      return;
    }

    setCascadedConnecting(true);
    const controller = new AbortController();
    connectAbortRef.current = controller;
    try {
      const namedSttProfile =
        voicePrefs.stt_profile && voicePrefs.stt_profile !== "custom"
          ? voicePrefs.stt_profile
          : undefined;
      const startOptions: DictationStartOptions | undefined = namedSttProfile
        ? {
            profile: namedSttProfile,
            language: effectiveStt.language,
          }
        : effectiveStt.provider !== "auto"
          ? {
              provider: effectiveStt.provider,
              model: effectiveStt.model,
              language: effectiveStt.language,
            }
          : undefined;
      const session = await DictationSession.start(
        {
          onPartial: (text) => {
            setDraftInterim(text);
            if (text.trim()) scheduleSilenceCommit();
          },
          onFinal: (text) => {
            const trimmed = text.trim();
            setDraftInterim("");
            if (trimmed) {
              setDraftFinals((prev) => (prev ? `${prev} ${trimmed}` : trimmed));
              scheduleSilenceCommit();
            }
          },
          onError: (msg) => {
            dictationRef.current = null;
            setCascadedListening(false);
            setErrorMessage(msg);
            showToast(msg);
          },
        },
        controller.signal,
        startOptions,
      );
      if (controller.signal.aborted) {
        session.cancel();
        return;
      }
      dictationRef.current = session;
      setCascadedListening(true);
    } catch (err) {
      if (controller.signal.aborted) return;
      const msg = err instanceof Error ? err.message : "Could not start microphone.";
      setErrorMessage(msg);
      showToast(msg);
    } finally {
      if (connectAbortRef.current === controller) {
        connectAbortRef.current = null;
      }
      setCascadedConnecting(false);
    }
  }, [
    cascadedConnecting,
    effectiveStt,
    scheduleSilenceCommit,
    serverDictationAvailable,
    voicePrefs.stt_profile,
  ]);

  // Track elapsed agent work time while waiting on a cascaded turn.
  useEffect(() => {
    if (!isAgentRunning && !waitingForReply) {
      setAgentElapsedS(0);
      return;
    }
    const timer = setInterval(() => {
      setAgentElapsedS((s) => s + 1);
    }, 1000);
    return () => clearInterval(timer);
  }, [isAgentRunning, waitingForReply]);

  // Automatically read aloud newly completed assistant replies when waiting in cascaded mode.
  useEffect(() => {
    if (mode !== "cascaded" || !waitingForReply) return;
    if (!resolvedLatestReply || !resolvedLatestReply.text.trim()) return;
    if (resolvedLatestReply.id === lastSpokenReplyIdRef.current) return;
    if (isAgentRunning) return;

    lastSpokenReplyIdRef.current = resolvedLatestReply.id;
    setWaitingForReply(false);
    void startReadAloud(`conv-${resolvedLatestReply.id}`, resolvedLatestReply.text, voiceScope);
  }, [isAgentRunning, resolvedLatestReply, mode, voiceScope, waitingForReply]);

  // Start / stop GPT-Live WebRTC + sideband connection.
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
    if (liveClientRef.current || liveState === "connecting") return;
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
      const client = await VoiceLiveClient.start({
        targetSessionId: sessionId,
        model: liveSelection.model,
        voice: liveSelection.voice,
        confirmDispatch: liveSelection.confirmDispatch,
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
              return [receipt, ...prev].slice(0, 12);
            });
          },
          onConnectionState: (st) => {
            if (typeof st.sideband_connected === "boolean") {
              setSidebandConnected(st.sideband_connected);
            }
            if (st.state === "closed") {
              liveClientRef.current = null;
              setLiveState("idle");
              setLiveMuted(false);
            }
          },
          onError: (msg) => {
            setErrorMessage(msg);
            showToast(msg);
          },
        },
      });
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
      const msg = err instanceof Error ? err.message : "Could not connect GPT-Live session.";
      setLiveState("error");
      setErrorMessage(msg);
      showToast(msg);
    } finally {
      if (connectAbortRef.current === controller) {
        connectAbortRef.current = null;
      }
    }
  }, [liveState, sessionId, voiceCaps, voicePrefs]);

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
    if (browserRecRef.current) {
      try {
        browserRecRef.current.abort();
      } catch {
        // Ignore abort errors.
      }
      browserRecRef.current = null;
    }
    if (dictationRef.current) {
      dictationRef.current.cancel();
      dictationRef.current = null;
    }
    stopReadAloud();
    void stopLiveConnection();
    onClose();
  }, [abortPendingConnect, clearSilenceTimer, onClose, stopLiveConnection]);

  // Teardown local audio & sideband on unmount or session switch without touching the agent.
  useEffect(() => {
    return () => {
      clearSilenceTimer();
      connectAbortRef.current?.abort();
      connectAbortRef.current = null;
      if (browserRecRef.current) {
        try {
          browserRecRef.current.abort();
        } catch {
          // Ignore abort errors.
        }
        browserRecRef.current = null;
      }
      dictationRef.current?.cancel();
      dictationRef.current = null;
      stopReadAloud();
      const client = liveClientRef.current;
      liveClientRef.current = null;
      if (client) void client.close();
    };
  }, [clearSilenceTimer, sessionId]);

  const switchMode = useCallback(
    (nextMode: VoiceConversationMode) => {
      if (nextMode === mode) return;
      setErrorMessage(null);
      clearSilenceTimer();
      abortPendingConnect();
      if (browserRecRef.current) {
        try {
          browserRecRef.current.abort();
        } catch {
          // Ignore abort errors.
        }
        browserRecRef.current = null;
        setCascadedListening(false);
      }
      if (dictationRef.current) {
        dictationRef.current.cancel();
        dictationRef.current = null;
        setCascadedListening(false);
      }
      stopReadAloud();
      if (liveClientRef.current) {
        void stopLiveConnection();
      }
      setMode(nextMode);
    },
    [abortPendingConnect, clearSilenceTimer, mode, stopLiveConnection],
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
              Live (GPT-Live)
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
            ) : isAgentRunning || waitingForReply ? (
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
              disabled={cascadedConnecting}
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
              disabled={!combinedDraft}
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

      {/* Live (GPT-Live WebRTC + Sideband) Body */}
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
                    : "Click Connect live voice to start a full-duplex GPT-Live session attached to this agent."}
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
                  {receipt.instruction ?? receipt.message_preview}
                </pre>
              </div>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  size="sm"
                  disabled={receiptBusyId === receipt.receipt_id}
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
                disabled={liveState === "connecting"}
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
