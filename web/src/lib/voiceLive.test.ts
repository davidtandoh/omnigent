import { afterEach, expect, it, vi } from "vitest";
import { authenticatedFetch } from "./identity";
import { VoiceLiveClient } from "./voiceLive";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn(), resolveSessionHost: vi.fn() }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

it("releases a microphone granted after event transport loss and preserves the session until End", async () => {
  const snapshot = { voice_session_id: "voice", expires_in_s: 600, transcript: [], receipts: [] };
  vi.mocked(authenticatedFetch).mockResolvedValue(Response.json(snapshot));
  let grant!: (stream: unknown) => void;
  const mic = vi.fn(
    () =>
      new Promise((resolve) => {
        grant = resolve;
      }),
  );
  const peer = vi.fn();
  const stop = vi.fn();
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: mic } });
  vi.stubGlobal("RTCPeerConnection", peer);
  let disconnect!: () => void;
  vi.stubGlobal(
    "WebSocket",
    class {
      onmessage?: (event: { data: string }) => void;
      onclose?: (event: { code: number }) => void;
      close = vi.fn();
      constructor() {
        disconnect = () => this.onclose?.({ code: 1006 });
        queueMicrotask(() =>
          this.onmessage?.({ data: JSON.stringify({ type: "snapshot", session: snapshot }) }),
        );
      }
    },
  );
  let client!: VoiceLiveClient;
  const start = VoiceLiveClient.start({
    targetSessionId: "chat",
    onSession: (handle) => {
      client = handle;
    },
  });
  await vi.waitFor(() => expect(mic).toHaveBeenCalledTimes(1));
  disconnect();
  await expect(start).rejects.toThrow(/disconnected/i);
  grant({ getTracks: () => [{ stop }] });
  await Promise.resolve();
  expect(stop).toHaveBeenCalledTimes(1);
  expect(peer).not.toHaveBeenCalled();
  expect(authenticatedFetch).toHaveBeenCalledTimes(1);
  await client.close();
  expect(authenticatedFetch).toHaveBeenLastCalledWith(
    "/v1/voice/sessions/voice",
    { method: "DELETE" },
    undefined,
  );
});
