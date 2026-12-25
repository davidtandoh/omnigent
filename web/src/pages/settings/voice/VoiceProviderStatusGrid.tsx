"use client";

import {
  SettingsDataRegion,
  settingsOverlayProps,
  settingsRuntimeChoiceProps,
} from "@/pages/settings/search/settingsOwnership";
import { CheckCircle2Icon, CloudIcon, KeyRoundIcon, MicIcon, Trash2Icon } from "lucide-react";
import { SettingsGroup } from "@/components/SettingsGroup";
import {
  VOICE_SERVER_PROFILE_ENTRY,
  VOICE_SERVER_PROVIDERS_ENTRY,
} from "@/pages/settings/search/catalog/voice";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import {
  settingsControlProps,
  settingsDescriptionId,
} from "@/pages/settings/search/settingsControl";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { VoiceProfileCapability, VoiceProviderCapability } from "@/lib/capabilities";
import { findProvider, unavailableReasonText } from "@/lib/voicePreferences";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

function credentialSourceLabel(source: string | undefined): string | null {
  switch (source) {
    case "keychain":
      return "Saved in server secret store";
    case "env":
      return "From server environment";
    case "config":
      return "From server config";
    case "unavailable":
      return "Credential unavailable";
    default:
      return null;
  }
}

export interface VoiceProviderStatusGridProps {
  sttProviders: readonly VoiceProviderCapability[];
  ttsProviders: readonly VoiceProviderCapability[];
  conversationProviders?: readonly VoiceProviderCapability[];
  profiles: readonly VoiceProfileCapability[];
  selectedProfile: string | undefined;
  voiceEnabled: boolean;
  cloudPolicyAllows: boolean;
  editingKeyProvider: string | null;
  apiKeyDraft: string;
  keyBusyProvider: string | null;
  onStartEditKey: (providerId: string) => void;
  onCancelEditKey: () => void;
  onApiKeyDraftChange: (next: string) => void;
  onSaveApiKey: (providerId: string) => void;
  onRemoveApiKey: (providerId: string) => void;
  onApplyProfile: (profile: VoiceProfileCapability) => void;
}

const EMPTY_PROVIDERS: readonly VoiceProviderCapability[] = [];

export function VoiceProviderStatusGrid({
  sttProviders,
  ttsProviders,
  conversationProviders = EMPTY_PROVIDERS,
  profiles,
  selectedProfile,
  voiceEnabled,
  cloudPolicyAllows,
  editingKeyProvider,
  apiKeyDraft,
  keyBusyProvider,
  onStartEditKey,
  onCancelEditKey,
  onApiKeyDraftChange,
  onSaveApiKey,
  onRemoveApiKey,
  onApplyProfile,
}: VoiceProviderStatusGridProps) {
  const liveConversationProviders = conversationProviders.filter((p) => p.id !== "cascaded");
  const providerIds = Array.from(
    new Set(
      [...sttProviders, ...ttsProviders, ...liveConversationProviders].map(
        (provider) => provider.id,
      ),
    ),
  );

  return (
    <SettingsGroup title="Server providers" testId="settings-group-voice-status">
      <SettingsItem entry={VOICE_SERVER_PROVIDERS_ENTRY} data-testid="voice-provider-status-grid">
        <SettingsDataRegion
          entry={VOICE_SERVER_PROVIDERS_ENTRY}
          region="credentials"
          className="grid gap-2.5 sm:grid-cols-2"
        >
          {providerIds.map((pid) => {
            const dictation = findProvider(sttProviders, pid);
            const synthesis = findProvider(ttsProviders, pid);
            const conversation = findProvider(liveConversationProviders, pid);
            const candidates = [dictation, synthesis, conversation].filter(
              (entry): entry is VoiceProviderCapability => entry !== undefined,
            );
            const item = candidates.find((entry) => entry.available) ?? candidates[0];
            if (!item) return null;
            const ready = item.available;
            const roles: string[] = [];
            const partialRoleReasons: string[] = [];
            if (dictation) {
              const roleUnavailable = ready && !dictation.available;
              roles.push(
                `Dictation · ${dictation.data_destination}${roleUnavailable ? " (Unavailable)" : ""}`,
              );
              if (roleUnavailable) {
                partialRoleReasons.push(
                  `Dictation unavailable: ${unavailableReasonText(dictation.unavailable_reason, pid)}`,
                );
              }
            }
            if (synthesis) {
              const roleUnavailable = ready && !synthesis.available;
              roles.push(
                `Read aloud · ${synthesis.data_destination}${roleUnavailable ? " (Unavailable)" : ""}`,
              );
              if (roleUnavailable) {
                partialRoleReasons.push(
                  `Read aloud unavailable: ${unavailableReasonText(synthesis.unavailable_reason, pid)}`,
                );
              }
            }
            if (conversation) {
              const roleUnavailable = ready && !conversation.available;
              roles.push(
                `Live conversation · ${conversation.data_destination}${roleUnavailable ? " (Unavailable)" : ""}`,
              );
              if (roleUnavailable) {
                partialRoleReasons.push(
                  `Live conversation unavailable: ${unavailableReasonText(conversation.unavailable_reason, pid)}`,
                );
              }
            }
            const canManageCardCredentials =
              Boolean(dictation || synthesis) && item.external_data && item.can_manage_credentials;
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
                    {item.label || pid}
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
                <p className="text-xs text-muted-foreground">{roles.join(" / ")}</p>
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
                {partialRoleReasons.map((reason) => (
                  <p key={reason} className="text-xs text-muted-foreground">
                    {reason}
                  </p>
                ))}
                {canManageCardCredentials && (
                  <VoiceCredentialCard
                    provider={item}
                    ready={ready}
                    voiceEnabled={voiceEnabled}
                    cloudPolicyAllows={cloudPolicyAllows}
                    editing={editingKeyProvider === pid}
                    draft={apiKeyDraft}
                    busy={keyBusyProvider === pid}
                    onStartEdit={() => onStartEditKey(pid)}
                    onCancelEdit={onCancelEditKey}
                    onDraftChange={onApiKeyDraftChange}
                    onSave={() => onSaveApiKey(pid)}
                    onRemove={() => onRemoveApiKey(pid)}
                  />
                )}
              </div>
            );
          })}
        </SettingsDataRegion>
      </SettingsItem>

      {profiles.length > 0 && (profiles.length > 1 || profiles[0].id !== selectedProfile) && (
        <SettingsItem
          entry={VOICE_SERVER_PROFILE_ENTRY}
          className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4"
        >
          <SettingsEntryLabel entry={VOICE_SERVER_PROFILE_ENTRY} />
          <Select
            value={selectedProfile ?? ""}
            onValueChange={(value) => {
              const chosen = profiles.find((p) => p.id === value);
              if (chosen) onApplyProfile(chosen);
            }}
          >
            <SelectTrigger
              {...settingsControlProps(VOICE_SERVER_PROFILE_ENTRY, "select")}
              aria-describedby={settingsDescriptionId(VOICE_SERVER_PROFILE_ENTRY)}
              className="w-56"
              data-testid="voice-profile-select"
            >
              <SelectValue placeholder="Choose profile" />
            </SelectTrigger>
            <SelectContent {...settingsOverlayProps(VOICE_SERVER_PROFILE_ENTRY, "select")}>
              {profiles.map((p) => (
                <SelectItem
                  {...settingsRuntimeChoiceProps(VOICE_SERVER_PROFILE_ENTRY, "select")}
                  key={p.id}
                  value={p.id}
                >
                  {p.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </SettingsItem>
      )}
    </SettingsGroup>
  );
}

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

const DEFAULT_CREDENTIAL_HINT = {
  placeholder: "Paste API key",
  note: "Stored write-only in the server secret store.",
};

interface VoiceCredentialCardProps {
  provider: VoiceProviderCapability;
  ready: boolean;
  voiceEnabled: boolean;
  cloudPolicyAllows: boolean;
  editing: boolean;
  draft: string;
  busy: boolean;
  onStartEdit: () => void;
  onCancelEdit: () => void;
  onDraftChange: (next: string) => void;
  onSave: () => void;
  onRemove: () => void;
}

function VoiceCredentialCard({
  provider,
  ready,
  voiceEnabled,
  cloudPolicyAllows,
  editing,
  draft,
  busy,
  onStartEdit,
  onCancelEdit,
  onDraftChange,
  onSave,
  onRemove,
}: VoiceCredentialCardProps) {
  const pid = provider.id;
  const label = provider.label || pid;
  const hint = CREDENTIAL_HINTS[pid] ?? DEFAULT_CREDENTIAL_HINT;

  const saveButtonProps = {
    type: "button",
    size: "sm",
    onClick: onSave,
    "data-testid": `voice-api-key-save-${pid}`,
  } as const;
  const configureButtonProps = {
    type: "button",
    size: "sm",
    variant: "outline",
    disabled:
      !voiceEnabled || !cloudPolicyAllows || busy || provider.credential_source === "config",
    onClick: onStartEdit,
    "data-testid": `voice-api-key-configure-${pid}`,
  } as const;

  return (
    <div className="mt-1.5 border-t border-border/60 pt-2">
      {editing && voiceEnabled && cloudPolicyAllows && provider.credential_source !== "config" ? (
        <div className="flex flex-col gap-2">
          <Input
            type="password"
            autoComplete="off"
            spellCheck={false}
            data-settings-row-field="key"
            aria-label={`${label} API key`}
            placeholder={hint.placeholder}
            value={draft}
            onChange={(e) => onDraftChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") onSave();
              if (e.key === "Escape") onCancelEdit();
            }}
            disabled={busy}
            data-testid={`voice-api-key-input-${pid}`}
          />
          <p className="text-[11px] text-muted-foreground">{hint.note}</p>
          <div className="flex items-center gap-2">
            {busy ? (
              <Button {...saveButtonProps} disabled data-settings-row-action="saving">
                Saving…
              </Button>
            ) : (
              <Button
                {...saveButtonProps}
                disabled={draft.trim().length < 8}
                data-settings-row-action="save"
              >
                Save key
              </Button>
            )}
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={busy}
              onClick={onCancelEdit}
              data-settings-row-action="cancel"
            >
              Cancel
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          {ready ? (
            <Button {...configureButtonProps} data-settings-row-action="replace">
              <KeyRoundIcon className="mr-1.5 size-3.5" />
              Replace API key
            </Button>
          ) : (
            <Button {...configureButtonProps} data-settings-row-action="configure">
              <KeyRoundIcon className="mr-1.5 size-3.5" />
              Configure API key
            </Button>
          )}
          {provider.has_stored_credential && (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={busy}
              onClick={onRemove}
              data-settings-row-action="remove"
              data-testid={`voice-api-key-remove-${pid}`}
            >
              <Trash2Icon className="mr-1 size-3.5" />
              Remove saved key
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
