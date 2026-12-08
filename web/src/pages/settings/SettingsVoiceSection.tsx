"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { toast } from "sonner";
import {
  CheckCircle2Icon,
  CloudIcon,
  KeyRoundIcon,
  Loader2Icon,
  MicIcon,
  RefreshCwIcon,
  ShieldAlertIcon,
  SquareIcon,
  Trash2Icon,
  Volume2Icon,
} from "lucide-react";
import { SettingsGroup } from "@/components/SettingsGroup";
import { SettingsLabel } from "@/components/SettingsLabel";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import type { VoiceProfileCapability } from "@/lib/capabilities";
import { startReadAloud, stopReadAloud, useReadAloudState } from "@/lib/readAloud";
import {
  fetchVoiceCapabilities,
  fetchVoiceSettings,
  findProvider,
  isCloudVoiceProvider,
  removeVoiceProviderCredential,
  saveVoiceProviderCredential,
  saveVoiceSettings,
  unavailableReasonText,
  useLiveVoiceCapabilities,
  useVoicePreferences,
  writeVoicePreferences,
  type VoicePreferences,
} from "@/lib/voicePreferences";
import {
  VOICE_CLOUD_OPT_IN_ENTRY,
  VOICE_CONVERSATION_CONFIRM_ENTRY,
  VOICE_CONVERSATION_MODE_ENTRY,
  VOICE_CONVERSATION_MODEL_ENTRY,
  VOICE_CONVERSATION_TURN_MODE_ENTRY,
  VOICE_CONVERSATION_VOICE_ENTRY,
  VOICE_STT_KEYTERMS_ENTRY,
  VOICE_STT_LANGUAGE_ENTRY,
  VOICE_STT_MODEL_ENTRY,
  VOICE_STT_PROVIDER_ENTRY,
  VOICE_TTS_MODEL_ENTRY,
  VOICE_TTS_PROVIDER_ENTRY,
  VOICE_TTS_SANITIZE_ENTRY,
  VOICE_TTS_SPEED_ENTRY,
  VOICE_TTS_VOICE_ENTRY,
} from "@/pages/settings/search/catalog/voice";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { cn } from "@/lib/utils";

const SPEED_OPTIONS = [
  { value: "0.75", label: "0.75× (Slower)" },
  { value: "0.9", label: "0.9×" },
  { value: "1", label: "1.0× (Normal)" },
  { value: "1.15", label: "1.15×" },
  { value: "1.25", label: "1.25× (Brisk)" },
  { value: "1.5", label: "1.5× (Fast)" },
] as const;

const TEST_READ_ALOUD_ID = "settings-voice-test";
const TEST_READ_ALOUD_SAMPLE =
  "Omnigent read aloud is ready. Code blocks and secrets are skipped automatically when speech-safe formatting is enabled.";

const CREDENTIAL_HINTS: Record<string, { placeholder: string; note: string }> = {
  openai: {
    placeholder: "sk-…",
    note: "OpenAI Platform API key (supports API orgs linked to ChatGPT Pro credits). Stored write-only in the server secret store.",
  },
  elevenlabs: {
    placeholder: "sk_…",
    note: "ElevenLabs API key (xi-api-key). Stored write-only in the server secret store.",
  },
};

function credentialSourceLabel(source: string | undefined): string | null {
  switch (source) {
    case "keychain":
      return "Saved in server secret store";
    case "env":
      return "From server environment";
    case "config":
      return "From server config";
    default:
      return null;
  }
}

/**
 * Voice Settings section (``/settings/voice``).
 *
 * Configures provider-neutral Dictation (STT) and Read Aloud (TTS) preferences
 * while keeping API keys strictly server-side. Cloud providers require explicit
 * opt-in and show clear server readiness and data-destination notices.
 */
export function SettingsVoiceSection() {
  const serverInfo = useServerInfo();
  const prefs = useVoicePreferences();
  const readAloud = useReadAloudState();

  const bootCaps = serverInfo !== "loading" ? (serverInfo.voice ?? null) : null;
  const caps = useLiveVoiceCapabilities(bootCaps);
  const [refreshing, setRefreshing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [languageDraft, setLanguageDraft] = useState(prefs.stt_language ?? "");
  const [keytermsDraft, setKeytermsDraft] = useState(prefs.stt_keyterms.join(", "));
  const [editingKeyProvider, setEditingKeyProvider] = useState<string | null>(null);
  const [apiKeyDraft, setApiKeyDraft] = useState("");
  const [keyBusyProvider, setKeyBusyProvider] = useState<string | null>(null);

  useEffect(() => {
    setLanguageDraft(prefs.stt_language ?? "");
  }, [prefs.stt_language]);

  useEffect(() => {
    setKeytermsDraft(prefs.stt_keyterms.join(", "));
  }, [prefs.stt_keyterms]);

  useEffect(() => {
    let active = true;
    void (async () => {
      const [, remoteSettings] = await Promise.all([
        fetchVoiceCapabilities(),
        fetchVoiceSettings(),
      ]);
      if (!active) return;
      if (remoteSettings) {
        setLanguageDraft(remoteSettings.stt_language ?? "");
        setKeytermsDraft(remoteSettings.stt_keyterms.join(", "));
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const persistPrefs = useCallback(async (next: VoicePreferences) => {
    writeVoicePreferences(next);
    setSaving(true);
    try {
      await saveVoiceSettings(next);
    } catch {
      // Keep local preference active even if server persistence is unavailable (e.g. older server).
    } finally {
      setSaving(false);
    }
  }, []);

  const refreshCapabilities = useCallback(async () => {
    setRefreshing(true);
    try {
      await fetchVoiceCapabilities();
    } finally {
      setRefreshing(false);
    }
  }, []);

  const handleSaveApiKey = useCallback(
    async (providerId: string) => {
      const trimmed = apiKeyDraft.trim();
      if (trimmed.length < 8) {
        toast.error("API key looks too short.");
        return;
      }
      setKeyBusyProvider(providerId);
      try {
        await saveVoiceProviderCredential(providerId, trimmed);
        setApiKeyDraft("");
        setEditingKeyProvider(null);
        toast.success(
          `${providerId === "openai" ? "OpenAI" : "ElevenLabs"} API key saved on server.`,
        );
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "Failed to save API key.");
      } finally {
        setKeyBusyProvider(null);
      }
    },
    [apiKeyDraft],
  );

  const handleRemoveApiKey = useCallback(async (providerId: string) => {
    setKeyBusyProvider(providerId);
    try {
      await removeVoiceProviderCredential(providerId);
      setApiKeyDraft("");
      setEditingKeyProvider(null);
      toast.success(`Saved ${providerId === "openai" ? "OpenAI" : "ElevenLabs"} API key removed.`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to remove API key.");
    } finally {
      setKeyBusyProvider(null);
    }
  }, []);

  const sttProviders = useMemo(() => caps?.transcription_providers ?? [], [caps]);
  const ttsProviders = useMemo(() => caps?.synthesis_providers ?? [], [caps]);
  const conversationProviders = useMemo(() => caps?.conversation_providers ?? [], [caps]);
  const profiles = useMemo(() => caps?.profiles ?? [], [caps]);

  const selectedSttDescriptor = useMemo(
    () => findProvider(sttProviders, prefs.stt_provider),
    [sttProviders, prefs.stt_provider],
  );
  const selectedTtsDescriptor = useMemo(
    () => findProvider(ttsProviders, prefs.tts_provider),
    [ttsProviders, prefs.tts_provider],
  );
  const openaiLiveDescriptor = useMemo(
    () => findProvider(conversationProviders, "openai-live"),
    [conversationProviders],
  );

  const cloudPolicyAllows = caps?.allow_cloud !== false;
  const sttUsesCloud = isCloudVoiceProvider(prefs.stt_provider);
  const ttsUsesCloud = isCloudVoiceProvider(prefs.tts_provider);

  const applyProfile = useCallback(
    (profile: VoiceProfileCapability) => {
      const nextStt = profile.transcription?.provider ?? "auto";
      const nextTts = profile.synthesis?.provider ?? "browser";
      const needsCloud = isCloudVoiceProvider(nextStt) || isCloudVoiceProvider(nextTts);
      void persistPrefs({
        ...prefs,
        profile: profile.id,
        stt_provider: nextStt,
        stt_model: profile.transcription?.model ?? null,
        stt_language: profile.transcription?.language ?? prefs.stt_language,
        stt_keyterms: profile.transcription?.keyterms ?? prefs.stt_keyterms,
        tts_provider: nextTts,
        tts_model: profile.synthesis?.model ?? null,
        tts_voice: profile.synthesis?.voice ?? null,
        tts_speed: profile.synthesis?.speed ?? prefs.tts_speed,
        cloud_opt_in: needsCloud ? prefs.cloud_opt_in : prefs.cloud_opt_in,
      });
    },
    [persistPrefs, prefs],
  );

  const commitLanguage = useCallback(() => {
    const cleaned = languageDraft.trim() || null;
    if (cleaned !== prefs.stt_language) {
      void persistPrefs({ ...prefs, profile: "custom", stt_language: cleaned });
    }
  }, [languageDraft, persistPrefs, prefs]);

  const commitKeyterms = useCallback(() => {
    const parsed = keytermsDraft
      .split(",")
      .map((s) => s.trim())
      .filter((s) => s.length > 0 && s.length <= 64);
    const deduped = Array.from(new Set(parsed)).slice(0, 50);
    if (deduped.join(",") !== prefs.stt_keyterms.join(",")) {
      void persistPrefs({ ...prefs, profile: "custom", stt_keyterms: deduped });
    }
  }, [keytermsDraft, persistPrefs, prefs]);

  const isTestingAudio = readAloud.activeId === TEST_READ_ALOUD_ID;
  const handleTestReadAloud = useCallback(async () => {
    if (isTestingAudio) {
      stopReadAloud();
      return;
    }
    const result = await startReadAloud(TEST_READ_ALOUD_ID, TEST_READ_ALOUD_SAMPLE, prefs, caps);
    if (!result.ok && result.error) {
      toast.error(result.error);
    }
  }, [isTestingAudio, prefs, caps]);

  return (
    <div className="py-8" data-testid="settings-voice-section">
      <div className="mb-6 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-foreground">Voice</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Configure speech-to-text dictation and read-aloud synthesis. Credentials remain on the
            server; local and browser providers stay the default unless you opt into cloud speech.
          </p>
        </div>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={refreshing}
          onClick={() => void refreshCapabilities()}
          data-testid="voice-refresh-capabilities"
        >
          <RefreshCwIcon className={cn("mr-1.5 size-3.5", refreshing && "animate-spin")} />
          Refresh status
        </Button>
      </div>

      {/* Server Provider Status */}
      <SettingsGroup title="Server providers" testId="settings-group-voice-status">
        <div className="grid gap-2.5 sm:grid-cols-2" data-testid="voice-provider-status-grid">
          {["openai", "elevenlabs", "sherpa", "browser"].map((pid) => {
            const stt = findProvider(sttProviders, pid);
            const tts = findProvider(ttsProviders, pid);
            const item = stt ?? tts;
            if (!item) return null;
            const ready = item.available;
            const roles: string[] = [];
            if (stt) roles.push("Dictation");
            if (tts) roles.push("Read aloud");
            return (
              <div
                key={pid}
                data-testid={`voice-provider-status-${pid}`}
                className="flex flex-col gap-1 rounded-lg border border-border bg-muted/20 px-3 py-2.5"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="flex items-center gap-1.5 text-sm font-medium text-foreground">
                    {item.external_data ? (
                      <CloudIcon className="size-3.5 text-muted-foreground" />
                    ) : (
                      <MicIcon className="size-3.5 text-muted-foreground" />
                    )}
                    {item.label}
                  </span>
                  <span
                    className={cn(
                      "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium",
                      ready
                        ? "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300"
                        : "bg-muted text-muted-foreground",
                    )}
                  >
                    {ready && <CheckCircle2Icon className="size-3" />}
                    {ready ? "Ready" : "Unavailable"}
                  </span>
                </div>
                <p className="text-xs text-muted-foreground">
                  {roles.join(" + ")} · {item.data_destination}
                </p>
                {credentialSourceLabel(item.credential_source) && (
                  <p className="text-xs text-muted-foreground">
                    {credentialSourceLabel(item.credential_source)}
                  </p>
                )}
                {!ready && (
                  <p className="text-xs text-muted-foreground">
                    {unavailableReasonText(item.unavailable_reason, pid)}
                  </p>
                )}
                {item.external_data && item.can_manage_credentials && (
                  <div className="mt-1.5 border-t border-border/60 pt-2">
                    {editingKeyProvider === pid ? (
                      <div className="flex flex-col gap-2">
                        <Input
                          type="password"
                          autoComplete="off"
                          spellCheck={false}
                          placeholder={CREDENTIAL_HINTS[pid]?.placeholder ?? "Paste API key"}
                          value={apiKeyDraft}
                          onChange={(e) => setApiKeyDraft(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") void handleSaveApiKey(pid);
                            if (e.key === "Escape") {
                              setEditingKeyProvider(null);
                              setApiKeyDraft("");
                            }
                          }}
                          disabled={keyBusyProvider === pid}
                          data-testid={`voice-api-key-input-${pid}`}
                        />
                        <p className="text-[11px] text-muted-foreground">
                          {CREDENTIAL_HINTS[pid]?.note}
                        </p>
                        <div className="flex items-center gap-2">
                          <Button
                            type="button"
                            size="sm"
                            disabled={keyBusyProvider === pid || apiKeyDraft.trim().length < 8}
                            onClick={() => void handleSaveApiKey(pid)}
                            data-testid={`voice-api-key-save-${pid}`}
                          >
                            {keyBusyProvider === pid ? "Saving…" : "Save key"}
                          </Button>
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            disabled={keyBusyProvider === pid}
                            onClick={() => {
                              setEditingKeyProvider(null);
                              setApiKeyDraft("");
                            }}
                          >
                            Cancel
                          </Button>
                        </div>
                      </div>
                    ) : (
                      <div className="flex flex-wrap items-center gap-2">
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={keyBusyProvider === pid}
                          onClick={() => {
                            setEditingKeyProvider(pid);
                            setApiKeyDraft("");
                          }}
                          data-testid={`voice-api-key-configure-${pid}`}
                        >
                          <KeyRoundIcon className="mr-1.5 size-3.5" />
                          {ready ? "Replace API key" : "Configure API key"}
                        </Button>
                        {item.credential_source === "keychain" && (
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            disabled={keyBusyProvider === pid}
                            onClick={() => void handleRemoveApiKey(pid)}
                            data-testid={`voice-api-key-remove-${pid}`}
                          >
                            <Trash2Icon className="mr-1 size-3.5" />
                            Remove saved key
                          </Button>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>

        {profiles.length > 1 && (
          <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
            <SettingsLabel
              label="Server voice profile"
              description="Apply a server-defined preset combining dictation and read-aloud settings."
            />
            <Select
              value={profiles.some((p) => p.id === prefs.profile) ? prefs.profile : "custom"}
              onValueChange={(value) => {
                const chosen = profiles.find((p) => p.id === value);
                if (chosen) applyProfile(chosen);
              }}
            >
              <SelectTrigger className="w-56" data-testid="voice-profile-select">
                <SelectValue placeholder="Choose profile" />
              </SelectTrigger>
              <SelectContent>
                {profiles.map((p) => (
                  <SelectItem key={p.id} value={p.id}>
                    {p.label}
                  </SelectItem>
                ))}
                <SelectItem value="custom">Custom</SelectItem>
              </SelectContent>
            </Select>
          </div>
        )}
      </SettingsGroup>

      {/* Privacy & Cloud Opt-In */}
      <div className="mt-6">
        <SettingsGroup title="Privacy & cloud opt-in" testId="settings-group-voice-privacy">
          <SettingsItem entry={VOICE_CLOUD_OPT_IN_ENTRY}>
            <div className="flex items-start justify-between gap-4">
              <SettingsEntryLabel entry={VOICE_CLOUD_OPT_IN_ENTRY} />
              <Switch
                {...settingsControlProps(VOICE_CLOUD_OPT_IN_ENTRY)}
                data-testid="voice-cloud-opt-in-switch"
                disabled={!cloudPolicyAllows}
                checked={cloudPolicyAllows && prefs.cloud_opt_in}
                onCheckedChange={(checked) =>
                  void persistPrefs({ ...prefs, cloud_opt_in: checked })
                }
              />
            </div>
            {!cloudPolicyAllows && (
              <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
                <ShieldAlertIcon className="size-3.5 shrink-0" />
                This server is running in local-only voice mode (cloud speech disabled by policy).
              </p>
            )}
            {(sttUsesCloud || ttsUsesCloud) && !prefs.cloud_opt_in && cloudPolicyAllows && (
              <p
                className="mt-2 flex items-center gap-1.5 text-xs text-amber-700 dark:text-amber-300"
                data-testid="voice-cloud-opt-in-warning"
              >
                <ShieldAlertIcon className="size-3.5 shrink-0" />
                Cloud opt-in is currently off. Turn it on above before using OpenAI or ElevenLabs.
              </p>
            )}
          </SettingsItem>
        </SettingsGroup>
      </div>

      {/* Dictation (STT) */}
      <div className="mt-6">
        <SettingsGroup title="Dictation (Speech-to-Text)" testId="settings-group-voice-stt">
          <SettingsItem entry={VOICE_STT_PROVIDER_ENTRY}>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <SettingsEntryLabel entry={VOICE_STT_PROVIDER_ENTRY} />
              <Select
                value={prefs.stt_provider}
                onValueChange={(value) => {
                  const desc = findProvider(sttProviders, value);
                  void persistPrefs({
                    ...prefs,
                    profile: "custom",
                    stt_provider: value,
                    stt_model: desc?.default_model ?? null,
                  });
                }}
              >
                <SelectTrigger
                  {...settingsControlProps(VOICE_STT_PROVIDER_ENTRY)}
                  className="w-60"
                  data-testid="voice-stt-provider-select"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="auto">Auto (Local / Browser default)</SelectItem>
                  {sttProviders.map((provider) => (
                    <SelectItem
                      key={provider.id}
                      value={provider.id}
                      disabled={!provider.available}
                    >
                      {provider.label}
                      {!provider.available ? " (Unavailable)" : ""}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            {selectedSttDescriptor?.external_data && (
              <p className="mt-2 text-xs text-muted-foreground">
                Audio is streamed transiently to {selectedSttDescriptor.data_destination} while
                recording. Dictation inserts text into the composer and never sends automatically.
              </p>
            )}
          </SettingsItem>

          {selectedSttDescriptor && selectedSttDescriptor.models.length > 0 && (
            <div className="mt-4 border-t border-border pt-4">
              <SettingsItem entry={VOICE_STT_MODEL_ENTRY}>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <SettingsEntryLabel entry={VOICE_STT_MODEL_ENTRY} />
                  <Select
                    value={prefs.stt_model ?? selectedSttDescriptor.default_model ?? ""}
                    onValueChange={(value) =>
                      void persistPrefs({ ...prefs, profile: "custom", stt_model: value })
                    }
                  >
                    <SelectTrigger
                      {...settingsControlProps(VOICE_STT_MODEL_ENTRY)}
                      className="w-60"
                      data-testid="voice-stt-model-select"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {selectedSttDescriptor.models.map((model) => (
                        <SelectItem key={model} value={model}>
                          {model}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </SettingsItem>
            </div>
          )}

          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_STT_LANGUAGE_ENTRY}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <SettingsEntryLabel entry={VOICE_STT_LANGUAGE_ENTRY} />
                <Input
                  {...settingsControlProps(VOICE_STT_LANGUAGE_ENTRY)}
                  className="w-60"
                  placeholder="Auto (e.g. en, en-GB)"
                  value={languageDraft}
                  onChange={(e) => setLanguageDraft(e.target.value)}
                  onBlur={commitLanguage}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") commitLanguage();
                  }}
                  data-testid="voice-stt-language-input"
                />
              </div>
            </SettingsItem>
          </div>

          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_STT_KEYTERMS_ENTRY}>
              <div className="flex flex-col gap-2">
                <SettingsEntryLabel entry={VOICE_STT_KEYTERMS_ENTRY} />
                <Input
                  {...settingsControlProps(VOICE_STT_KEYTERMS_ENTRY)}
                  placeholder="e.g. Omnigent, Keel, pytest, FastAPI, WebRTC"
                  value={keytermsDraft}
                  onChange={(e) => setKeytermsDraft(e.target.value)}
                  onBlur={commitKeyterms}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") commitKeyterms();
                  }}
                  data-testid="voice-stt-keyterms-input"
                />
              </div>
            </SettingsItem>
          </div>
        </SettingsGroup>
      </div>

      {/* Read Aloud (TTS) */}
      <div className="mt-6">
        <SettingsGroup title="Read Aloud (Text-to-Speech)" testId="settings-group-voice-tts">
          <SettingsItem entry={VOICE_TTS_PROVIDER_ENTRY}>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <SettingsEntryLabel entry={VOICE_TTS_PROVIDER_ENTRY} />
              <Select
                value={prefs.tts_provider}
                onValueChange={(value) => {
                  const desc = findProvider(ttsProviders, value);
                  void persistPrefs({
                    ...prefs,
                    profile: "custom",
                    tts_provider: value,
                    tts_model: desc?.default_model ?? null,
                    tts_voice: desc?.default_voice ?? null,
                  });
                }}
              >
                <SelectTrigger
                  {...settingsControlProps(VOICE_TTS_PROVIDER_ENTRY)}
                  className="w-60"
                  data-testid="voice-tts-provider-select"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {ttsProviders.length > 0 ? (
                    ttsProviders.map((provider) => (
                      <SelectItem
                        key={provider.id}
                        value={provider.id}
                        disabled={!provider.available}
                      >
                        {provider.label}
                        {!provider.available ? " (Unavailable)" : ""}
                      </SelectItem>
                    ))
                  ) : (
                    <SelectItem value="browser">Browser Speech Synthesis</SelectItem>
                  )}
                </SelectContent>
              </Select>
            </div>
          </SettingsItem>

          {selectedTtsDescriptor && selectedTtsDescriptor.models.length > 0 && (
            <div className="mt-4 border-t border-border pt-4">
              <SettingsItem entry={VOICE_TTS_MODEL_ENTRY}>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <SettingsEntryLabel entry={VOICE_TTS_MODEL_ENTRY} />
                  <Select
                    value={prefs.tts_model ?? selectedTtsDescriptor.default_model ?? ""}
                    onValueChange={(value) =>
                      void persistPrefs({ ...prefs, profile: "custom", tts_model: value })
                    }
                  >
                    <SelectTrigger
                      {...settingsControlProps(VOICE_TTS_MODEL_ENTRY)}
                      className="w-60"
                      data-testid="voice-tts-model-select"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {selectedTtsDescriptor.models.map((model) => (
                        <SelectItem key={model} value={model}>
                          {model}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </SettingsItem>
            </div>
          )}

          {selectedTtsDescriptor && selectedTtsDescriptor.voices.length > 0 && (
            <div className="mt-4 border-t border-border pt-4">
              <SettingsItem entry={VOICE_TTS_VOICE_ENTRY}>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <SettingsEntryLabel entry={VOICE_TTS_VOICE_ENTRY} />
                  <Select
                    value={prefs.tts_voice ?? selectedTtsDescriptor.default_voice ?? ""}
                    onValueChange={(value) =>
                      void persistPrefs({ ...prefs, profile: "custom", tts_voice: value })
                    }
                  >
                    <SelectTrigger
                      {...settingsControlProps(VOICE_TTS_VOICE_ENTRY)}
                      className="w-60"
                      data-testid="voice-tts-voice-select"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {selectedTtsDescriptor.voices.map((voice) => (
                        <SelectItem key={voice.id} value={voice.id}>
                          {voice.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </SettingsItem>
            </div>
          )}

          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_TTS_SPEED_ENTRY}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <SettingsEntryLabel entry={VOICE_TTS_SPEED_ENTRY} />
                <Select
                  value={String(prefs.tts_speed)}
                  onValueChange={(value) => {
                    const parsed = Number.parseFloat(value);
                    if (Number.isFinite(parsed)) {
                      void persistPrefs({ ...prefs, profile: "custom", tts_speed: parsed });
                    }
                  }}
                >
                  <SelectTrigger
                    {...settingsControlProps(VOICE_TTS_SPEED_ENTRY)}
                    className="w-60"
                    data-testid="voice-tts-speed-select"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {SPEED_OPTIONS.map((opt) => (
                      <SelectItem key={opt.value} value={opt.value}>
                        {opt.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </SettingsItem>
          </div>

          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_TTS_SANITIZE_ENTRY}>
              <div className="flex items-start justify-between gap-4">
                <SettingsEntryLabel entry={VOICE_TTS_SANITIZE_ENTRY} />
                <Switch
                  {...settingsControlProps(VOICE_TTS_SANITIZE_ENTRY)}
                  data-testid="voice-tts-sanitize-switch"
                  checked={prefs.tts_sanitize_mode === "speech_safe"}
                  onCheckedChange={(checked) =>
                    void persistPrefs({
                      ...prefs,
                      profile: "custom",
                      tts_sanitize_mode: checked ? "speech_safe" : "plain",
                    })
                  }
                />
              </div>
            </SettingsItem>
          </div>

          <div className="mt-4 flex items-center justify-between gap-3 border-t border-border pt-4">
            <span className="text-xs text-muted-foreground">
              {saving
                ? "Saving preferences…"
                : "Preferences apply immediately to dictation and read aloud."}
            </span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void handleTestReadAloud()}
              data-testid="voice-tts-test-button"
            >
              {isTestingAudio && readAloud.phase === "loading" ? (
                <Loader2Icon className="mr-1.5 size-3.5 animate-spin" />
              ) : isTestingAudio ? (
                <SquareIcon className="mr-1.5 size-3 fill-current" />
              ) : (
                <Volume2Icon className="mr-1.5 size-3.5" />
              )}
              {isTestingAudio ? "Stop test" : "Test read aloud"}
            </Button>
          </div>
        </SettingsGroup>
      </div>

      {/* Voice Conversation (Slices 3 & 4) */}
      <div className="mt-6">
        <SettingsGroup
          title="Voice Conversation (Turn-based & GPT-Live)"
          testId="settings-group-voice-conversation"
        >
          <SettingsItem entry={VOICE_CONVERSATION_MODE_ENTRY}>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <SettingsEntryLabel entry={VOICE_CONVERSATION_MODE_ENTRY} />
              <Select
                value={prefs.conversation_mode}
                onValueChange={(value) => {
                  const nextMode = value === "live" ? "live" : "cascaded";
                  void persistPrefs({
                    ...prefs,
                    profile: "custom",
                    conversation_mode: nextMode,
                    conversation_provider: nextMode === "live" ? "openai-live" : "cascaded",
                    conversation_model:
                      nextMode === "live"
                        ? (prefs.conversation_model ?? openaiLiveDescriptor?.default_model ?? null)
                        : prefs.conversation_model,
                    conversation_voice:
                      nextMode === "live"
                        ? (prefs.conversation_voice ?? openaiLiveDescriptor?.default_voice ?? null)
                        : prefs.conversation_voice,
                  });
                }}
              >
                <SelectTrigger
                  {...settingsControlProps(VOICE_CONVERSATION_MODE_ENTRY)}
                  className="w-60"
                  data-testid="voice-conversation-mode-select"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="cascaded">Turn-based (STT → Agent → TTS)</SelectItem>
                  <SelectItem
                    value="live"
                    disabled={openaiLiveDescriptor ? !openaiLiveDescriptor.available : false}
                  >
                    Live (OpenAI GPT-Live WebRTC)
                    {openaiLiveDescriptor && !openaiLiveDescriptor.available
                      ? " (Unavailable)"
                      : ""}
                  </SelectItem>
                </SelectContent>
              </Select>
            </div>
            <p className="mt-2 text-xs text-muted-foreground">
              Open a session and click the waveform button beside the composer microphone to start a
              voice conversation attached to that agent.
            </p>
          </SettingsItem>

          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_CONVERSATION_TURN_MODE_ENTRY}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <SettingsEntryLabel entry={VOICE_CONVERSATION_TURN_MODE_ENTRY} />
                <Select
                  value={prefs.conversation_turn_mode}
                  onValueChange={(value) =>
                    void persistPrefs({
                      ...prefs,
                      profile: "custom",
                      conversation_turn_mode: value === "silence" ? "silence" : "manual",
                    })
                  }
                >
                  <SelectTrigger
                    {...settingsControlProps(VOICE_CONVERSATION_TURN_MODE_ENTRY)}
                    className="w-60"
                    data-testid="voice-conversation-turn-mode-select"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="manual">Manual confirm (Push-to-talk)</SelectItem>
                    <SelectItem value="silence">Auto-send after silence pause</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </SettingsItem>
          </div>

          {openaiLiveDescriptor && openaiLiveDescriptor.models.length > 0 && (
            <div className="mt-4 border-t border-border pt-4">
              <SettingsItem entry={VOICE_CONVERSATION_MODEL_ENTRY}>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <SettingsEntryLabel entry={VOICE_CONVERSATION_MODEL_ENTRY} />
                  <Select
                    value={prefs.conversation_model ?? openaiLiveDescriptor.default_model ?? ""}
                    onValueChange={(value) =>
                      void persistPrefs({ ...prefs, profile: "custom", conversation_model: value })
                    }
                  >
                    <SelectTrigger
                      {...settingsControlProps(VOICE_CONVERSATION_MODEL_ENTRY)}
                      className="w-60"
                      data-testid="voice-conversation-model-select"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {openaiLiveDescriptor.models.map((model) => (
                        <SelectItem key={model} value={model}>
                          {model}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </SettingsItem>
            </div>
          )}

          {openaiLiveDescriptor && openaiLiveDescriptor.voices.length > 0 && (
            <div className="mt-4 border-t border-border pt-4">
              <SettingsItem entry={VOICE_CONVERSATION_VOICE_ENTRY}>
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <SettingsEntryLabel entry={VOICE_CONVERSATION_VOICE_ENTRY} />
                  <Select
                    value={prefs.conversation_voice ?? openaiLiveDescriptor.default_voice ?? ""}
                    onValueChange={(value) =>
                      void persistPrefs({ ...prefs, profile: "custom", conversation_voice: value })
                    }
                  >
                    <SelectTrigger
                      {...settingsControlProps(VOICE_CONVERSATION_VOICE_ENTRY)}
                      className="w-60"
                      data-testid="voice-conversation-voice-select"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {openaiLiveDescriptor.voices.map((voice) => (
                        <SelectItem key={voice.id} value={voice.id}>
                          {voice.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              </SettingsItem>
            </div>
          )}

          <div className="mt-4 border-t border-border pt-4">
            <SettingsItem entry={VOICE_CONVERSATION_CONFIRM_ENTRY}>
              <div className="flex items-start justify-between gap-4">
                <SettingsEntryLabel entry={VOICE_CONVERSATION_CONFIRM_ENTRY} />
                <Switch
                  {...settingsControlProps(VOICE_CONVERSATION_CONFIRM_ENTRY)}
                  data-testid="voice-conversation-confirm-switch"
                  checked={prefs.conversation_confirm_dispatch}
                  onCheckedChange={(checked) =>
                    void persistPrefs({
                      ...prefs,
                      profile: "custom",
                      conversation_confirm_dispatch: checked,
                    })
                  }
                />
              </div>
            </SettingsItem>
          </div>
        </SettingsGroup>
      </div>
    </div>
  );
}
