/**
 * MockHostAdapter — a fake HostAdapter for dev / browser harness.
 *
 * Fabricates a current message and fires onMessageChange after a short delay
 * so the panel goes through the full connect → context → load-events flow.
 * No real OAuth — acquireBackendSession returns a dummy token that will 404
 * unless a backend is running with LOCAL_DEV auth disabled.
 */
import type { HostAdapter, HostCapabilities, MessageRef, SessionToken } from "./contract";

const MOCK_MESSAGE: MessageRef = {
  messageId: "mock-message-001",
  internetMessageId: "<mock-001@example.com>",
  threadId: "mock-thread-001",
  mailboxId: "mock-mailbox-001",
};

export class MockHostAdapter implements HostAdapter {
  private _listeners: Array<(ref: MessageRef | null) => void> = [];
  private _currentMessage: MessageRef | null = null;

  constructor() {
    // Simulate the host delivering the first message after 800ms.
    setTimeout(() => {
      this._currentMessage = MOCK_MESSAGE;
      for (const cb of this._listeners) cb(MOCK_MESSAGE);
    }, 800);
  }

  provider(): "microsoft" | "google" {
    return "google";
  }

  async acquireBackendSession(): Promise<SessionToken> {
    // In the dev harness, return a LOCAL_DEV placeholder token.
    // The backend must have LOCAL_DEV auth enabled (auth_method=local_dev).
    return {
      token: "dev-mock-session-token",
      expiresAt: new Date(Date.now() + 3600_000).toISOString(),
    };
  }

  currentMessage(): MessageRef | null {
    return this._currentMessage;
  }

  onMessageChange(cb: (ref: MessageRef | null) => void): () => void {
    this._listeners.push(cb);
    return () => {
      this._listeners = this._listeners.filter((l) => l !== cb);
    };
  }

  revealMessage(ref: MessageRef): void {
    console.info("[MockHostAdapter] revealMessage", ref);
    // In a real host this would focus the message in the mail client.
    // In the dev harness, just log it.
  }

  hostTheme(): "light" | "dark" {
    // Respect the system color scheme preference.
    if (typeof window !== "undefined" && window.matchMedia?.("(prefers-color-scheme: dark)").matches) {
      return "dark";
    }
    return "light";
  }

  capabilities(): HostCapabilities {
    return {
      canPin: false,
      canBadge: false,
      supportsCompose: false,
    };
  }

  /**
   * Simulate switching to a different message (useful for testing anchoring).
   */
  simulateMessageChange(ref: MessageRef | null): void {
    this._currentMessage = ref;
    for (const cb of this._listeners) cb(ref);
  }
}
