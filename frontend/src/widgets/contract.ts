/**
 * Widget-plugin contract (T03.W1).
 *
 * A *widget plugin* is third-party UI rendered INSIDE automailic's timeline, in a
 * sandboxed iframe slot. This is the inverse of `src/plugin/contract.ts`, which
 * is automailic running as a guest panel inside Gmail/Outlook. See
 * docs/widget-plugins.md for the full design.
 *
 * The host (automailic) and the widget communicate ONLY via `postMessage`. The
 * iframe is sandboxed WITHOUT `allow-same-origin`, so the widget runs in an
 * opaque origin and cannot touch host cookies, storage, or DOM. Every host
 * capability a widget may call must be declared in its manifest and granted by
 * the host; ungranted calls are rejected.
 */

/** A capability a widget may request. Granted per-widget, enforced host-side. */
export type WidgetCapability =
  | "read:conversation" // read the current conversation's events/metadata
  | "read:message" // read the message the user is currently viewing
  | "tool:invoke" // ask the host to invoke a gated tool (rides the approval gate)
  | "ui:resize" // request its own slot height
  | "ui:notify"; // surface a toast/notification through the host

/**
 * Static registration for a widget plugin. In production this is served by the
 * backend (a `WidgetManifest` record); here it is the typed shape the host slot
 * consumes. `entry` is either a remote https URL (origin-pinned) or, for trusted
 * first-party/dev widgets, inline `srcDoc` HTML.
 */
export interface WidgetManifest {
  id: string;
  name: string;
  /** Remote widget bundle URL. Origin is pinned for postMessage validation. */
  entryUrl?: string;
  /** Inline HTML for first-party/dev widgets (rendered via iframe srcDoc). */
  srcDoc?: string;
  /** Capabilities the widget is granted. The host honors no others. */
  capabilities: WidgetCapability[];
  /** Initial slot height in px before the widget requests its own. */
  initialHeight?: number;
}

/** A request to render a specific widget with bound props (e.g. from a tool result). */
export interface WidgetDescriptor {
  manifest: WidgetManifest;
  /** Arbitrary JSON props handed to the widget at init (must be structured-clonable). */
  props?: Record<string, unknown>;
}

// --- Host → widget messages ---------------------------------------------------

export interface WidgetInitMessage {
  type: "widget:init";
  widgetId: string;
  props: Record<string, unknown>;
  capabilities: WidgetCapability[];
  theme: "light" | "dark";
}

export interface WidgetContextMessage {
  type: "widget:context";
  /** Opaque context the host pushes on change (e.g. current messageId). */
  context: Record<string, unknown>;
}

export interface WidgetCallResponseMessage {
  type: "widget:response";
  requestId: string;
  ok: boolean;
  data?: unknown;
  error?: string;
}

export type HostToWidgetMessage =
  | WidgetInitMessage
  | WidgetContextMessage
  | WidgetCallResponseMessage;

// --- Widget → host messages ---------------------------------------------------

export interface WidgetReadyMessage {
  type: "widget:ready";
}

export interface WidgetResizeMessage {
  type: "widget:resize";
  height: number;
}

export interface WidgetCallMessage {
  type: "widget:call";
  requestId: string;
  capability: WidgetCapability;
  method: string;
  params?: Record<string, unknown>;
}

export interface WidgetEventMessage {
  type: "widget:event";
  name: string;
  payload?: Record<string, unknown>;
}

export type WidgetToHostMessage =
  | WidgetReadyMessage
  | WidgetResizeMessage
  | WidgetCallMessage
  | WidgetEventMessage;

/** Host-side handler for a capability-scoped `widget:call`. */
export type WidgetCallHandler = (
  capability: WidgetCapability,
  method: string,
  params: Record<string, unknown>,
) => Promise<unknown>;

export function isWidgetToHostMessage(value: unknown): value is WidgetToHostMessage {
  if (typeof value !== "object" || value === null) return false;
  const type = (value as { type?: unknown }).type;
  return (
    type === "widget:ready" ||
    type === "widget:resize" ||
    type === "widget:call" ||
    type === "widget:event"
  );
}
