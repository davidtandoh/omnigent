import { useChatStore } from "@/store/chatStore";
import { parseEvent } from "@/lib/sse";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as HostModule from "@/lib/host";
import { VoiceConversationPanel } from "./VoiceConversationPanel";
import type { DictationSessionEvents } from "@/lib/dictation";
import type { VoiceLiveCallbacks } from "@/lib/voiceLive";
import {
  DEFAULT_VOICE_PREFERENCES,
  fetchVoiceCapabilities,
  fetchVoiceSettings,
  resetVoicePreferencesCache,
  type VoicePreferences,
} from "@/lib/voicePreferences";

const mocks = vi.hoisted(() => ({
  hostFetch: vi.fn(),
  toast: vi.fn(),
  startReadAloud: vi.fn(),
  stopReadAloud: vi.fn(),
  readAloudPhase: "idle" as "idle" | "loading" | "playing",
  dictationEvents: null as DictationSessionEvents | null,
  dictationStop: vi.fn(async () => ""),
  dictationCancel: vi.fn(),
  liveCallbacks: null as VoiceLiveCallbacks | null,
  liveConfirm: vi.fn(),
  liveCancel: vi.fn(),
  liveInterruptPlayback: vi.fn(),
  liveSetMuted: vi.fn(),
  liveClose: vi.fn(async () => {}),
  voiceSettings: null as VoicePreferences | null,
  serverInfo: {
    dictation_available: true,
    voice: {
      enabled: true,
      allow_cloud: true,
      custom_cloud_allowed: true,
      default_profile: "local",
      default_dictation_engine: "sherpa",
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
          id: "openai",
          label: "OpenAI Realtime Transcription",
          roles: ["transcription"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI API",
          streaming: true,
          models: ["gpt-live-transcribe"],
          default_model: "gpt-live-transcribe",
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
      ],
      conversation_providers: [
        {
          id: "cascaded",
          label: "Turn-based (STT → Agent → TTS)",
          roles: ["conversation"],
          available: true,
          unavailable_reason: null,
          external_data: false,
          data_destination: "Local / Browser",
          streaming: true,
          models: [],
          default_model: null,
          voices: [],
          default_voice: null,
          supports_language: true,
          supports_keyterms: true,
          supports_speed: true,
        },
        {
          id: "openai-live",
          label: "OpenAI Realtime (WebRTC + Sideband)",
          roles: ["conversation"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI Realtime WebRTC + server sideband",
          streaming: true,
          models: ["gpt-realtime-2.1"],
          default_model: "gpt-realtime-2.1",
          voices: [{ id: "coral", label: "Coral" }],
          default_voice: "coral",
          supports_language: false,
          supports_keyterms: false,
          supports_speed: false,
        },
      ],
    },
  },
}));

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => mocks.serverInfo,
}));

vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  hostFetch: mocks.hostFetch,
}));

vi.mock("@/components/ui/toast", () => ({
  showToast: mocks.toast,
}));

vi.mock("@/lib/dictation", () => ({
  DictationSession: {
    start: vi.fn(async (events: DictationSessionEvents) => {
      mocks.dictationEvents = events;
      return {
        stop: mocks.dictationStop,
        cancel: mocks.dictationCancel,
      };
    }),
  },
}));

vi.mock("@/lib/readAloud", () => ({
  startReadAloud: mocks.startReadAloud,
  resumeReadAloud: vi.fn(),
  stopReadAloud: mocks.stopReadAloud,
  useReadAloudState: () => ({
    activeId: mocks.readAloudPhase === "idle" ? null : "conv-reply-2",
    phase: mocks.readAloudPhase,
    provider: "browser",
    error: null,
  }),
}));

vi.mock("@/lib/voiceLive", () => ({
  VoiceLiveClient: {
    start: vi.fn(async (opts: { callbacks?: VoiceLiveCallbacks }) => {
      mocks.liveCallbacks = opts.callbacks ?? null;
      return {
        voiceSessionId: "vs_test_1",
        setMuted: mocks.liveSetMuted,
        interruptPlayback: mocks.liveInterruptPlayback,
        confirmReceipt: mocks.liveConfirm,
        cancelReceipt: mocks.liveCancel,
        close: mocks.liveClose,
      };
    }),
  },
}));

describe("VoiceConversationPanel", () => {
  beforeEach(() => {
    window.localStorage?.clear?.();
    resetVoicePreferencesCache();
    mocks.voiceSettings = { ...DEFAULT_VOICE_PREFERENCES };
    mocks.hostFetch.mockReset().mockImplementation(async (path: string) => {
      if (path === "/v1/voice/capabilities") {
        return { ok: true, json: async () => mocks.serverInfo.voice };
      }
      if (path === "/v1/settings/voice") {
        return { ok: true, json: async () => mocks.voiceSettings };
      }
      return { ok: false, status: 404 };
    });
    mocks.toast.mockReset();
    mocks.startReadAloud.mockReset().mockResolvedValue({ ok: true });
    mocks.stopReadAloud.mockReset();
    mocks.readAloudPhase = "idle";
    mocks.dictationEvents = null;
    mocks.dictationStop.mockReset().mockResolvedValue("");
    mocks.dictationCancel.mockReset();
    mocks.liveCallbacks = null;
    mocks.liveConfirm.mockReset();
    mocks.liveCancel.mockReset();
    mocks.liveInterruptPlayback.mockReset();
    mocks.liveSetMuted.mockReset();
    mocks.liveClose.mockReset().mockResolvedValue(undefined);
  });

  afterEach(() => {
    cleanup();
  });

  it("runs turn-based cascaded lifecycle without duplicating tail text or interrupting the agent", async () => {
    await fetchVoiceCapabilities();
    await fetchVoiceSettings();

    const onSendTurn = vi.fn((_text: string, _target: string, id: string) => id);
    const onInterruptAgent = vi.fn();
    const onClose = vi.fn();
    mocks.dictationStop.mockImplementation(async () => {
      mocks.dictationEvents?.onFinal("now");
      return "";
    });

    render(
      <VoiceConversationPanel
        sessionId="sess_1"
        sessionLabel="Voice Feature"
        isAgentRunning={false}
        onSendTurn={onSendTurn}
        onInterruptAgent={onInterruptAgent}
        onClose={onClose}
      />,
    );

    fireEvent.click(screen.getByTestId("voice-cascaded-mic-toggle"));
    await waitFor(() => expect(mocks.dictationEvents).not.toBeNull());

    act(() => {
      mocks.dictationEvents?.onFinal("Run the backend voice tests");
      mocks.dictationEvents?.onPartial("please");
    });

    expect(screen.getByTestId("voice-cascaded-draft")).toHaveValue("Run the backend voice tests");
    expect(screen.getByTestId("voice-cascaded-interim")).toHaveTextContent("please");

    fireEvent.click(screen.getByTestId("voice-cascaded-send"));
    await waitFor(() => {
      expect(onSendTurn).toHaveBeenCalledTimes(1);
      expect(onSendTurn).toHaveBeenCalledWith(
        "Run the backend voice tests now",
        "sess_1",
        expect.stringMatching(/^[a-f0-9]{32}$/),
      );
    });

    // Agent finishes with a new completed reply -> auto-reads aloud via Read Aloud controller.
    mocks.readAloudPhase = "playing";
    function complete(id: string) {
      const ctx = {
        agent: null,
        depth: 0,
        turn: 0,
        timestamp: 0,
        responseId: "reply-2",
        itemId: "answer",
        createdAtS: 1,
      };
      const event = parseEvent("response.completed", {
        input_stable_id: id,
        response: { id: "reply-2", status: "completed", model: "test" },
      });
      if (event?.type !== "response_completed") throw new Error("Missing response");
      act(() =>
        useChatStore.setState({
          conversationId: "sess_1",
          activeResponse: {
            responseId: event.response.id,
            inputStableId: event.response.inputStableId,
            state: "completed",
            error: null,
          },
          blocks: [
            {
              type: "text_done",
              ctx,
              fullText: "All 42 voice tests passed.",
              hasCodeBlocks: false,
            },
            {
              type: "response_end",
              ctx: { ...ctx, itemId: null },
              status: "completed",
              response: event.response,
            },
          ],
        }),
      );
    }
    complete("unrelated");
    expect(mocks.startReadAloud).not.toHaveBeenCalled();
    complete(onSendTurn.mock.calls[0][2]);

    await waitFor(() => {
      expect(mocks.startReadAloud).toHaveBeenCalledWith(
        "sess_1:answer",
        "All 42 voice tests passed.",
        expect.any(String),
      );
    });

    // Stopping playback silences audio without interrupting the coding agent.
    fireEvent.click(screen.getByTestId("voice-stop-playback"));
    expect(mocks.stopReadAloud).toHaveBeenCalled();
    expect(onInterruptAgent).not.toHaveBeenCalled();

    // Ending conversation closes the panel without interrupting the agent.
    fireEvent.click(screen.getByTestId("voice-end-conversation"));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onInterruptAgent).not.toHaveBeenCalled();
  });

  it("retains the corrected draft if sending becomes blocked while dictation stops", async () => {
    await fetchVoiceCapabilities();
    await fetchVoiceSettings();
    let finish!: () => void;
    mocks.dictationStop.mockImplementation(
      () =>
        new Promise<string>((resolve) => {
          finish = () => {
            mocks.dictationEvents?.onFinal("corrected words");
            resolve("");
          };
        }),
    );
    const props = {
      sessionId: "sess_1",
      sessionLabel: "Voice",
      isAgentRunning: false,
      onSendTurn: vi.fn(),
      onClose: vi.fn(),
    };
    const view = render(<VoiceConversationPanel {...props} />);
    fireEvent.click(screen.getByTestId("voice-cascaded-mic-toggle"));
    await waitFor(() => expect(mocks.dictationEvents).not.toBeNull());
    act(() => mocks.dictationEvents?.onPartial("partial"));
    fireEvent.click(screen.getByTestId("voice-cascaded-send"));
    await waitFor(() => expect(mocks.dictationStop).toHaveBeenCalledTimes(1));
    view.rerender(<VoiceConversationPanel {...props} sendDisabled />);
    await act(async () => finish());
    expect(props.onSendTurn).not.toHaveBeenCalled();
    expect(screen.getByTestId("voice-cascaded-draft")).toHaveValue("corrected words");
  });

  it("runs OpenAI Realtime connection, shows verbatim confirmation instruction, and keeps playback stop separate", async () => {
    mocks.voiceSettings = {
      ...DEFAULT_VOICE_PREFERENCES,
      cloud_opt_in: true,
      conversation_mode: "live",
    };
    await fetchVoiceCapabilities();
    await fetchVoiceSettings();

    const fullInstruction = "Check deployment health\n```bash\nkubectl get pods\n```";
    const onInterruptAgent = vi.fn();
    mocks.liveConfirm.mockResolvedValue({
      receipt_id: "rcpt_1",
      idempotency_key: "idem_1",
      voice_session_id: "vs_test_1",
      target_session_id: "sess_1",
      action: "submit_user_turn",
      status: "accepted",
      instruction: fullInstruction,
      message_preview: "Check deployment health. Code block omitted.",
      session_item_id: "item_1",
      summary: "Dispatched to the coding session.",
      created_at: 1,
      updated_at: 2,
    });

    render(
      <VoiceConversationPanel
        sessionId="sess_1"
        sessionLabel="Ops Session"
        isAgentRunning={true}
        onSendTurn={vi.fn()}
        onInterruptAgent={onInterruptAgent}
        onClose={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByTestId("voice-live-connect"));
    await waitFor(() => expect(screen.getByTestId("voice-live-mute")).toBeInTheDocument());

    act(() => {
      mocks.liveCallbacks?.onTranscript?.({
        entry_id: "e1",
        role: "user",
        text: "Check deployment health",
        final: true,
        timestamp: 1,
      });
      mocks.liveCallbacks?.onReceipt?.({
        receipt_id: "rcpt_1",
        idempotency_key: "idem_1",
        voice_session_id: "vs_test_1",
        target_session_id: "sess_1",
        action: "submit_user_turn",
        status: "pending_confirmation",
        instruction: fullInstruction,
        message_preview: "Check deployment health. Code block omitted.",
        session_item_id: null,
        summary: null,
        created_at: 1,
        updated_at: 1,
      });
    });

    expect(screen.getByTestId("voice-live-captions")).toHaveTextContent("Check deployment health");
    expect(screen.getByTestId("voice-receipt-instruction-rcpt_1")).toHaveTextContent(
      "kubectl get pods",
    );

    fireEvent.click(screen.getByTestId("voice-receipt-approve-rcpt_1"));
    await waitFor(() => expect(mocks.liveConfirm).toHaveBeenCalledWith("rcpt_1"));

    // Stopping live playback cancels speech output only — never interrupts the coding agent.
    fireEvent.click(screen.getByTestId("voice-live-stop-playback"));
    expect(mocks.liveInterruptPlayback).toHaveBeenCalledTimes(1);
    expect(onInterruptAgent).not.toHaveBeenCalled();

    // Autoplay-blocked Safari audio surfaces an explicit Enable audio control.
    act(() => mocks.liveCallbacks?.onAudioBlocked?.(true));
    expect(screen.getByTestId("voice-live-enable-audio")).toBeInTheDocument();
  });

  it("auto-restarts browser speech recognition across pauses and rejects direct shell input", async () => {
    mocks.voiceSettings = {
      ...DEFAULT_VOICE_PREFERENCES,
      stt_profile: "custom",
      stt_provider: "browser",
    };
    await fetchVoiceCapabilities();
    await fetchVoiceSettings();

    let starts = 0;
    const recognition = {
      continuous: false,
      interimResults: false,
      lang: "",
      onresult: null as ((event: unknown) => void) | null,
      onerror: null as ((event: { error?: string }) => void) | null,
      onend: null as (() => void) | null,
      onspeechstart: null as (() => void) | null,
      start: () => {
        starts += 1;
      },
      stop: () => {
        recognition.onend?.();
      },
      abort: () => {
        recognition.onend?.();
      },
    };
    vi.stubGlobal(
      "SpeechRecognition",
      vi.fn(function () {
        return recognition;
      }),
    );

    const onSendTurn = vi.fn();
    const onBeforeMicStart = vi.fn();
    const onMicActiveChange = vi.fn();
    try {
      render(
        <VoiceConversationPanel
          sessionId="sess_1"
          sessionLabel="Voice"
          isAgentRunning={false}
          onSendTurn={onSendTurn}
          onBeforeMicStart={onBeforeMicStart}
          onMicActiveChange={onMicActiveChange}
          onClose={vi.fn()}
        />,
      );

      fireEvent.click(screen.getByTestId("voice-cascaded-mic-toggle"));
      expect(onBeforeMicStart).toHaveBeenCalledTimes(1);
      expect(starts).toBe(1);

      // Safari pause emits no-speech + onend; panel restarts instead of dropping dictation.
      act(() => {
        recognition.onerror?.({ error: "no-speech" });
        recognition.onend?.();
      });
      expect(starts).toBe(2);

      // Direct shell command prefix is rejected on cascaded voice send.
      act(() => {
        recognition.onresult?.({
          resultIndex: 0,
          results: { length: 1, 0: { isFinal: true, 0: { transcript: "!pwd" } } },
        });
      });
      fireEvent.click(screen.getByTestId("voice-cascaded-send"));
      await waitFor(() =>
        expect(screen.getByText(/direct shell input is unavailable/i)).toBeInTheDocument(),
      );
      expect(onSendTurn).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
