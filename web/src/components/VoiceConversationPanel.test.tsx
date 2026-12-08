import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { VoiceConversationPanel } from "./VoiceConversationPanel";
import type { DictationSessionEvents } from "@/lib/dictation";
import type { VoiceLiveCallbacks } from "@/lib/voiceLive";
import {
  DEFAULT_VOICE_PREFERENCES,
  resetVoicePreferencesCache,
  writeVoicePreferences,
} from "@/lib/voicePreferences";

const mocks = vi.hoisted(() => ({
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
  serverInfo: {
    dictation_available: true,
    voice: {
      enabled: true,
      allow_cloud: true,
      default_profile: "local",
      default_dictation_engine: "sherpa",
      default_dictation_available: true,
      profiles: [],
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
          label: "OpenAI GPT-Live (WebRTC + Sideband)",
          roles: ["conversation"],
          available: true,
          unavailable_reason: null,
          external_data: true,
          data_destination: "OpenAI Realtime WebRTC + server sideband",
          streaming: true,
          models: ["gpt-live-1.1"],
          default_model: "gpt-live-1.1",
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

  it("runs Slice 3 cascaded turn lifecycle and keeps playback stop separate from agent interrupt", async () => {
    const onSendTurn = vi.fn();
    const onInterruptAgent = vi.fn();
    const onClose = vi.fn();

    const { rerender } = render(
      <VoiceConversationPanel
        sessionId="sess_1"
        sessionLabel="Voice Feature"
        isAgentRunning={false}
        latestAssistantReply={{ id: "reply-1", text: "Older reply." }}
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

    expect(screen.getByTestId("voice-cascaded-draft")).toHaveTextContent(
      "Run the backend voice tests please",
    );

    fireEvent.click(screen.getByTestId("voice-cascaded-send"));
    await waitFor(() => {
      expect(onSendTurn).toHaveBeenCalledTimes(1);
      expect(onSendTurn).toHaveBeenCalledWith("Run the backend voice tests please");
    });

    // Agent finishes with a new completed reply → auto-reads aloud via Slice 2 TTS seam.
    mocks.readAloudPhase = "playing";
    rerender(
      <VoiceConversationPanel
        sessionId="sess_1"
        sessionLabel="Voice Feature"
        isAgentRunning={false}
        latestAssistantReply={{ id: "reply-2", text: "All 42 voice tests passed." }}
        onSendTurn={onSendTurn}
        onInterruptAgent={onInterruptAgent}
        onClose={onClose}
      />,
    );

    await waitFor(() => {
      expect(mocks.startReadAloud).toHaveBeenCalledWith(
        "conv-reply-2",
        "All 42 voice tests passed.",
        expect.anything(),
        expect.anything(),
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

  it("runs Slice 4 GPT-Live connection, captions, explicit receipt confirmation, and playback interrupt", async () => {
    writeVoicePreferences({
      ...DEFAULT_VOICE_PREFERENCES,
      cloud_opt_in: true,
      conversation_mode: "live",
      conversation_provider: "openai-live",
      conversation_confirm_dispatch: true,
    });

    const onInterruptAgent = vi.fn();
    mocks.liveConfirm.mockResolvedValue({
      receipt_id: "rcpt_1",
      idempotency_key: "idem_1",
      voice_session_id: "vs_test_1",
      target_session_id: "sess_1",
      action: "submit_user_turn",
      status: "accepted",
      message_preview: "Check deployment health",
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
        latestAssistantReply={null}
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
        message_preview: "Check deployment health",
        session_item_id: null,
        summary: null,
        created_at: 1,
        updated_at: 1,
      });
    });

    expect(screen.getByTestId("voice-live-captions")).toHaveTextContent("Check deployment health");
    expect(screen.getByTestId("voice-receipt-confirm-rcpt_1")).toBeInTheDocument();

    // Operator explicitly confirms dispatch.
    fireEvent.click(screen.getByTestId("voice-receipt-approve-rcpt_1"));
    await waitFor(() => expect(mocks.liveConfirm).toHaveBeenCalledWith("rcpt_1"));

    // Stopping live voice playback never interrupts the running coding agent.
    fireEvent.click(screen.getByTestId("voice-live-stop-playback"));
    expect(mocks.liveInterruptPlayback).toHaveBeenCalledTimes(1);
    expect(onInterruptAgent).not.toHaveBeenCalled();
  });
});
