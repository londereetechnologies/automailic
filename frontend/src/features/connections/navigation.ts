import { useEffect, useRef } from "react";

// Cross-surface hand-offs for the Connections screen, as window events the workspace listens
// for — so any surface (an alert card, a timeline card, the screen itself) can use them
// without importing the workspace or owning its navigation state:
//
//   openConnections({serverId?})   → the workspace shows Connections (and that server's row)
//   askAssistant({text, subject?}) → the workspace opens a new chat with the setup assistant,
//                                    `text` pre-filled in the composer (not sent)

export const OPEN_CONNECTIONS_EVENT = "automailic:open-connections";
export const ASK_ASSISTANT_EVENT = "automailic:ask-assistant";

export interface OpenConnectionsDetail {
  // A tool server to bring into view.
  serverId?: string;
}

export interface AskAssistantDetail {
  // The sentence the composer starts with; the person finishes it and sends.
  text: string;
  // The new chat's title in the sidebar.
  subject?: string;
}

const MAX_TEXT = 500;

function record(event: Event): Record<string, unknown> {
  const detail = (event as CustomEvent<unknown>).detail;
  return detail && typeof detail === "object" ? (detail as Record<string, unknown>) : {};
}

function readOpen(event: Event): OpenConnectionsDetail {
  const serverId = record(event).serverId;
  return typeof serverId === "string" && serverId ? { serverId } : {};
}

function readAsk(event: Event): AskAssistantDetail | null {
  const detail = record(event);
  if (typeof detail.text !== "string") return null;
  const text = detail.text.slice(0, MAX_TEXT);
  const subject = typeof detail.subject === "string" && detail.subject.trim() ? detail.subject.trim().slice(0, 80) : undefined;
  return { text, subject };
}

export function openConnections(detail: OpenConnectionsDetail = {}): void {
  window.dispatchEvent(new CustomEvent<OpenConnectionsDetail>(OPEN_CONNECTIONS_EVENT, { detail }));
}

export function askAssistant(detail: AskAssistantDetail): void {
  window.dispatchEvent(new CustomEvent<AskAssistantDetail>(ASK_ASSISTANT_EVENT, { detail }));
}

/** The workspace's side: handle both hand-offs (the latest handlers are always used). */
export function useConnectionsNavigation(handlers: {
  onOpenConnections?: (detail: OpenConnectionsDetail) => void;
  onAskAssistant?: (detail: AskAssistantDetail) => void;
}): void {
  const ref = useRef(handlers);
  ref.current = handlers;
  useEffect(() => {
    const onOpen = (event: Event) => ref.current.onOpenConnections?.(readOpen(event));
    const onAsk = (event: Event) => {
      const detail = readAsk(event);
      if (detail) ref.current.onAskAssistant?.(detail);
    };
    window.addEventListener(OPEN_CONNECTIONS_EVENT, onOpen);
    window.addEventListener(ASK_ASSISTANT_EVENT, onAsk);
    return () => {
      window.removeEventListener(OPEN_CONNECTIONS_EVENT, onOpen);
      window.removeEventListener(ASK_ASSISTANT_EVENT, onAsk);
    };
  }, []);
}

/** For a surface that should get out of the way when Connections opens (e.g. a popover). */
export function useOnOpenConnections(listener: () => void): void {
  const ref = useRef(listener);
  ref.current = listener;
  useEffect(() => {
    const onOpen = () => ref.current();
    window.addEventListener(OPEN_CONNECTIONS_EVENT, onOpen);
    return () => window.removeEventListener(OPEN_CONNECTIONS_EVENT, onOpen);
  }, []);
}
