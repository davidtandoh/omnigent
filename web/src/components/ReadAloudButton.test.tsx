import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type * as HostModule from "@/lib/host";
import { ReadAloudButton } from "./ReadAloudButton";
import { stopReadAloud } from "@/lib/readAloud";
import {
  DEFAULT_VOICE_PREFERENCES,
  resetVoicePreferencesCache,
  writeVoicePreferences,
} from "@/lib/voicePreferences";

const mocks = vi.hoisted(() => ({
  toast: vi.fn(),
  hostFetch: vi.fn(),
  serverInfo: {
    dictation_available: false,
    voice: {
      enabled: true,
      allow_cloud: true,
      default_profile: "local",
      default_dictation_engine: "sherpa",
      default_dictation_available: false,
      profiles: [],
      transcription_providers: [],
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
          models: ["gpt-4o-mini-tts"],
          default_model: "gpt-4o-mini-tts",
          voices: [{ id: "coral", label: "Coral" }],
          default_voice: "coral",
          supports_language: false,
          supports_keyterms: false,
          supports_speed: true,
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

vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  hostFetch: mocks.hostFetch,
}));

describe("ReadAloudButton", () => {
  const speakSpy = vi.fn();
  const cancelSpy = vi.fn();

  beforeEach(() => {
    window.localStorage?.clear?.();
    resetVoicePreferencesCache();
    stopReadAloud();
    mocks.toast.mockReset();
    mocks.hostFetch.mockReset();
    speakSpy.mockReset();
    cancelSpy.mockReset();

    Object.defineProperty(window, "speechSynthesis", {
      configurable: true,
      value: { speak: speakSpy, cancel: cancelSpy },
    });
    class MockUtterance {
      text: string;
      rate = 1;
      onend: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(text: string) {
        this.text = text;
      }
    }
    Object.defineProperty(window, "SpeechSynthesisUtterance", {
      configurable: true,
      value: MockUtterance,
    });
  });

  afterEach(() => {
    stopReadAloud();
    cleanup();
  });

  it("plays and stops completed assistant replies via Browser Speech Synthesis by default", () => {
    render(
      <TooltipProvider>
        <ReadAloudButton messageId="msg-1" text={"All tests pass.\n```ts\nconst x = 1;\n```"} />
      </TooltipProvider>,
    );

    const btn = screen.getByTestId("read-aloud-message");
    expect(btn).toHaveAttribute("data-read-aloud-state", "idle");

    fireEvent.click(btn);
    expect(speakSpy).toHaveBeenCalledTimes(1);
    const utterance = speakSpy.mock.calls[0][0] as { text: string };
    expect(utterance.text).toContain("All tests pass.");
    expect(utterance.text).toContain("Code block omitted.");
    expect(utterance.text).not.toContain("const x = 1");
    expect(btn).toHaveAttribute("data-read-aloud-state", "playing");

    // Clicking again stops playback immediately.
    fireEvent.click(btn);
    expect(cancelSpy).toHaveBeenCalled();
    expect(btn).toHaveAttribute("data-read-aloud-state", "idle");
  });

  it("streams server TTS when OpenAI is explicitly opted in and stops cleanly", async () => {
    writeVoicePreferences({
      ...DEFAULT_VOICE_PREFERENCES,
      tts_provider: "openai",
      tts_model: "gpt-4o-mini-tts",
      tts_voice: "coral",
      cloud_opt_in: true,
    });

    const playSpy = vi.fn().mockResolvedValue(undefined);
    const pauseSpy = vi.fn();
    const revokeSpy = vi.fn();
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL: () => "blob:voice-test",
      revokeObjectURL: revokeSpy,
    });
    class MockAudio {
      src: string;
      onended: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(src: string) {
        this.src = src;
      }
      play = playSpy;
      pause = pauseSpy;
    }
    vi.stubGlobal("Audio", MockAudio);
    mocks.hostFetch.mockResolvedValue({
      ok: true,
      blob: async () => new Blob(["ID3"], { type: "audio/mpeg" }),
    });

    render(
      <TooltipProvider>
        <ReadAloudButton messageId="msg-2" text="Deployment is healthy." />
      </TooltipProvider>,
    );

    const btn = screen.getByTestId("read-aloud-message");
    fireEvent.click(btn);

    await waitFor(() => {
      expect(btn).toHaveAttribute("data-read-aloud-state", "playing");
    });
    expect(mocks.hostFetch).toHaveBeenCalledWith(
      "/v1/voice/tts",
      expect.objectContaining({ method: "POST" }),
      { hostless: true },
    );
    expect(playSpy).toHaveBeenCalledTimes(1);

    fireEvent.click(btn);
    expect(pauseSpy).toHaveBeenCalled();
    expect(revokeSpy).toHaveBeenCalledWith("blob:voice-test");
    expect(btn).toHaveAttribute("data-read-aloud-state", "idle");

    vi.unstubAllGlobals();
  });
});
