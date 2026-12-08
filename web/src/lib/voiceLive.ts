/**
 * Slice 4: GPT-Live WebRTC + Server-Side Sideband browser client.
 *
 * Exchanges media directly with OpenAI over WebRTC via server-relayed SDP
 * negotiation (``POST /v1/voice/sessions/{id}/negotiate``), while subscribing
 * to normalized captions and server-owned delegation receipts over
 * ``WS /v1/voice/sessions/{id}/events``.
 *
 * Permanent API keys never enter the browser. Closing or interrupting playback
 * never cancels any running coding agent turn on the target Omnigent session.
 */

import { hostFetch, resolveWebSocketUrl } from "./host";

export interface VoiceDelegationReceipt {
  receipt_id: string;
  idempotency_key: string;
  voice_session_id: string;
  target_session_id: string;
  action: string;
  status: "pending_confirmation" | "accepted" | "denied" | "completed" | "uncertain" | "cancelled";
  message_preview: string;
  session_item_id: string | null;
  summary: string | null;
  created_at: number;
  updated_at: number;
}

export interface VoiceLiveTranscriptEntry {
  entry_id: string;
  role: "user" | "assistant" | "system";
  text: string;
  final: boolean;
  timestamp: number;
}

export interface VoiceLiveSessionSnapshot {
  voice_session_id: string;
  target_session_id: string;
  provider: string;
  model: string;
  voice: string;
  state: string;
  confirm_dispatch: boolean;
  sideband_connected: boolean;
  expires_in_s: number;
  transcript: VoiceLiveTranscriptEntry[];
  receipts: VoiceDelegationReceipt[];
}

export interface VoiceLiveCallbacks {
  onSnapshot?: (snapshot: VoiceLiveSessionSnapshot) => void;
  onTranscript?: (entry: VoiceLiveTranscriptEntry) => void;
  onReceipt?: (receipt: VoiceDelegationReceipt) => void;
  onConnectionState?: (state: { state: string; sideband_connected?: boolean }) => void;
  onError?: (message: string) => void;
}

export interface StartVoiceLiveOptions {
  targetSessionId: string;
  model?: string | null;
  voice?: string | null;
  confirmDispatch?: boolean;
  callbacks?: VoiceLiveCallbacks;
}

async function parseErrorDetail(res: Response, fallback: string): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body.detail === "string" && body.detail.trim()) return body.detail;
  } catch {
    // Non-JSON error response.
  }
  return fallback;
}

export function supportsWebRtcLive(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof RTCPeerConnection !== "undefined" &&
    typeof navigator !== "undefined" &&
    typeof navigator.mediaDevices?.getUserMedia === "function"
  );
}

export class VoiceLiveClient {
  readonly voiceSessionId: string;
  private readonly pc: RTCPeerConnection;
  private readonly mediaStream: MediaStream;
  private readonly audioEl: HTMLAudioElement;
  private readonly dataChannel: RTCDataChannel;
  private readonly eventWs: WebSocket;
  private closed = false;

  private constructor(
    voiceSessionId: string,
    pc: RTCPeerConnection,
    mediaStream: MediaStream,
    audioEl: HTMLAudioElement,
    dataChannel: RTCDataChannel,
    eventWs: WebSocket,
  ) {
    this.voiceSessionId = voiceSessionId;
    this.pc = pc;
    this.mediaStream = mediaStream;
    this.audioEl = audioEl;
    this.dataChannel = dataChannel;
    this.eventWs = eventWs;
  }

  static async start(options: StartVoiceLiveOptions): Promise<VoiceLiveClient> {
    if (!supportsWebRtcLive()) {
      throw new Error("Live WebRTC voice is not supported in this browser.");
    }

    // 1. Create server-owned, session-bound voice session.
    const createRes = await hostFetch(
      "/v1/voice/sessions",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          target_session_id: options.targetSessionId,
          model: options.model ?? null,
          voice: options.voice ?? null,
          confirm_dispatch: options.confirmDispatch !== false,
        }),
      },
      { hostless: true },
    );
    if (!createRes.ok) {
      throw new Error(
        await parseErrorDetail(createRes, `Could not start live voice (${createRes.status})`),
      );
    }
    const created = (await createRes.json()) as VoiceLiveSessionSnapshot;
    const voiceSessionId = created.voice_session_id;
    options.callbacks?.onSnapshot?.(created);

    let mediaStream: MediaStream | null = null;
    let pc: RTCPeerConnection | null = null;
    let audioEl: HTMLAudioElement | null = null;
    let eventWs: WebSocket | null = null;

    const cleanupOnError = () => {
      eventWs?.close();
      pc?.close();
      if (mediaStream) {
        for (const track of mediaStream.getTracks()) track.stop();
      }
      if (audioEl) {
        audioEl.pause();
        audioEl.srcObject = null;
      }
      void hostFetch(
        `/v1/voice/sessions/${encodeURIComponent(voiceSessionId)}`,
        { method: "DELETE" },
        { hostless: true },
      ).catch(() => {});
    };

    try {
      // 2. Acquire microphone with echo cancellation so remote audio never re-triggers input.
      mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });

      // 3. Configure WebRTC peer connection + remote playback element + oai-events DataChannel.
      pc = new RTCPeerConnection();
      audioEl = document.createElement("audio");
      audioEl.autoplay = true;
      pc.ontrack = (event) => {
        if (audioEl && event.streams[0]) {
          audioEl.srcObject = event.streams[0];
          void audioEl.play().catch(() => {});
        }
      };
      for (const track of mediaStream.getTracks()) {
        pc.addTrack(track, mediaStream);
      }
      const dataChannel = pc.createDataChannel("oai-events");

      // 4. Open authenticated server-side event WebSocket for captions & delegation receipts.
      eventWs = new WebSocket(
        resolveWebSocketUrl(`/v1/voice/sessions/${encodeURIComponent(voiceSessionId)}/events`),
      );
      eventWs.onmessage = (msg) => {
        if (typeof msg.data !== "string") return;
        let frame: Record<string, unknown>;
        try {
          frame = JSON.parse(msg.data) as Record<string, unknown>;
        } catch {
          return;
        }
        const kind = frame.type;
        if (kind === "snapshot" && frame.session && typeof frame.session === "object") {
          options.callbacks?.onSnapshot?.(frame.session as VoiceLiveSessionSnapshot);
        } else if (kind === "transcript") {
          options.callbacks?.onTranscript?.({
            entry_id: String(frame.entry_id ?? ""),
            role: (frame.role as VoiceLiveTranscriptEntry["role"]) ?? "assistant",
            text: String(frame.text ?? ""),
            final: frame.final === true,
            timestamp: typeof frame.timestamp === "number" ? frame.timestamp : Date.now() / 1000,
          });
        } else if (
          (kind === "delegation_confirmation_required" || kind === "delegation_receipt_updated") &&
          frame.receipt &&
          typeof frame.receipt === "object"
        ) {
          options.callbacks?.onReceipt?.(frame.receipt as VoiceDelegationReceipt);
        } else if (kind === "connection_state") {
          options.callbacks?.onConnectionState?.({
            state: String(frame.state ?? "active"),
            sideband_connected:
              typeof frame.sideband_connected === "boolean" ? frame.sideband_connected : undefined,
          });
        } else if (kind === "error" || kind === "delegation_denied") {
          const message = String(frame.message ?? frame.reason ?? "Live voice notice");
          options.callbacks?.onError?.(message);
        }
      };

      // 5. Generate SDP offer and negotiate via server (never exposes API key to browser).
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      const sdpOffer = pc.localDescription?.sdp ?? offer.sdp ?? "";

      const negotiateRes = await hostFetch(
        `/v1/voice/sessions/${encodeURIComponent(voiceSessionId)}/negotiate`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ sdp: sdpOffer }),
        },
        { hostless: true },
      );
      if (!negotiateRes.ok) {
        throw new Error(
          await parseErrorDetail(
            negotiateRes,
            `Live WebRTC negotiation failed (${negotiateRes.status})`,
          ),
        );
      }
      const negotiated = (await negotiateRes.json()) as {
        sdp_answer: string;
        sideband_connected?: boolean;
      };
      await pc.setRemoteDescription({ type: "answer", sdp: negotiated.sdp_answer });
      options.callbacks?.onConnectionState?.({
        state: "active",
        sideband_connected: negotiated.sideband_connected,
      });

      return new VoiceLiveClient(voiceSessionId, pc, mediaStream, audioEl, dataChannel, eventWs);
    } catch (err) {
      cleanupOnError();
      throw err;
    }
  }

  /** Mute or unmute local microphone transmission without dropping the live session. */
  setMuted(muted: boolean): void {
    for (const track of this.mediaStream.getAudioTracks()) {
      track.enabled = !muted;
    }
  }

  /** Interrupt live model speech playback immediately without touching any coding agent turn. */
  interruptPlayback(): void {
    if (this.closed) return;
    if (this.dataChannel.readyState === "open") {
      try {
        this.dataChannel.send(JSON.stringify({ type: "response.cancel" }));
        this.dataChannel.send(JSON.stringify({ type: "output_audio_buffer.clear" }));
      } catch {
        // Ignore transient data-channel send failures.
      }
    }
  }

  /** Explicitly confirm a pending delegation receipt so the server dispatches the turn. */
  async confirmReceipt(receiptId: string): Promise<VoiceDelegationReceipt | null> {
    const res = await hostFetch(
      `/v1/voice/sessions/${encodeURIComponent(this.voiceSessionId)}/receipts/${encodeURIComponent(receiptId)}/confirm`,
      { method: "POST" },
      { hostless: true },
    );
    if (!res.ok) {
      throw new Error(await parseErrorDetail(res, `Could not confirm dispatch (${res.status})`));
    }
    const body = (await res.json()) as { receipt?: VoiceDelegationReceipt };
    return body.receipt ?? null;
  }

  /** Cancel a pending delegation receipt without dispatching anything to the agent. */
  async cancelReceipt(receiptId: string): Promise<VoiceDelegationReceipt | null> {
    const res = await hostFetch(
      `/v1/voice/sessions/${encodeURIComponent(this.voiceSessionId)}/receipts/${encodeURIComponent(receiptId)}/cancel`,
      { method: "POST" },
      { hostless: true },
    );
    if (!res.ok) {
      throw new Error(await parseErrorDetail(res, `Could not cancel dispatch (${res.status})`));
    }
    const body = (await res.json()) as { receipt?: VoiceDelegationReceipt };
    return body.receipt ?? null;
  }

  /** End the live voice session and release mic/WebRTC/sideband without stopping coding work. */
  async close(): Promise<void> {
    if (this.closed) return;
    this.closed = true;
    try {
      this.eventWs.close();
    } catch {
      // Ignore close error.
    }
    try {
      this.pc.close();
    } catch {
      // Ignore close error.
    }
    for (const track of this.mediaStream.getTracks()) track.stop();
    try {
      this.audioEl.pause();
      this.audioEl.srcObject = null;
    } catch {
      // Ignore audio teardown error.
    }
    await hostFetch(
      `/v1/voice/sessions/${encodeURIComponent(this.voiceSessionId)}`,
      { method: "DELETE" },
      { hostless: true },
    ).catch(() => {});
  }
}
