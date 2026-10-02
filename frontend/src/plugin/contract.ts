// FROZEN CONTRACT — keep byte-identical across all swarm lanes so worktrees merge cleanly.
import type { ReactElement } from "react";

export type Surface = "browser-wide" | "plugin-vertical";

export interface MessageRef {
  messageId: string;
  internetMessageId?: string;
  threadId?: string;
  mailboxId?: string;
}

export interface SessionToken {
  token: string;
  expiresAt?: string;
}

export interface HostCapabilities {
  canPin: boolean;
  canBadge: boolean;
  supportsCompose: boolean;
}

export interface HostAdapter {
  provider(): "microsoft" | "google";
  acquireBackendSession(): Promise<SessionToken>;
  currentMessage(): MessageRef | null;
  onMessageChange(cb: (ref: MessageRef | null) => void): () => void;
  revealMessage?(ref: MessageRef): void;
  hostTheme(): "light" | "dark";
  capabilities(): HostCapabilities;
}

export interface PluginPanelProps {
  adapter: HostAdapter;
  backendBaseUrl: string;
}

export type PluginPanelComponent = (props: PluginPanelProps) => ReactElement;
