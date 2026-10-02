# Widget Plugins — design & contract (T03.W1)

**Status:** Design spike + PoC · **Date:** 2026-06-21 · **Domain:** 03 (Platform Extensibility)

A **widget plugin** is third-party UI rendered **inside automailic's own timeline**,
in a sandboxed iframe slot, talking to the backend over a capability-scoped
message channel. This doc specifies how widgets register, render, and communicate,
and ships a working hello-world PoC.

## 1. Naming: widget plugins vs. `plugin_api.py`

The word "plugin" already exists in the codebase, pointing the **opposite**
direction. Disambiguate:

| | Direction | Who is the guest | Code |
|---|---|---|---|
| **Host plugin** (existing) | automailic runs **inside** Gmail/Outlook | automailic is the guest panel | `src/automailic/plugin_api.py`, `frontend/src/plugin/*` |
| **Widget plugin** (this doc) | third-party UI runs **inside** automailic | the widget is the guest | `frontend/src/widgets/*`, future `WidgetManifest` records |

They never share a trust boundary: a host plugin authenticates *automailic* to an
email client; a widget plugin sandboxes *untrusted UI* away from automailic. Keep
the names distinct — never call a widget plugin a "plugin" unqualified.

## 2. Where widgets render

A widget is a new timeline item kind. It is produced the same way other rich
items are: a **tool result** (or a rule effect) emits a `WidgetDescriptor`
(manifest id + props), the timeline builder turns it into a `widget` item, and
`ConversationTimeline` renders it through `<WidgetSlot>`. This reuses the existing
"tool result → timeline widget" path rather than inventing a parallel surface.

> **PoC scope:** the shipped PoC renders `<WidgetSlot>` directly (dev harness at
> `widget-dev.html`). Wiring a `widget` kind into `timeline/types.ts` +
> `buildTimeline.ts` + the backend `WidgetManifest` store is the follow-on
> implementation, intentionally deferred past this spike.

## 3. Trust model & sandboxing

- The iframe is `sandbox="allow-scripts"` **and nothing else** — critically **no
  `allow-same-origin`**. The widget therefore runs in an *opaque origin*: it
  cannot read host cookies, `localStorage`, or DOM, and cannot navigate the top
  frame. Its only link to the host is `postMessage`.
- **Inbound validation (host side):** accept a message only when
  `event.source === iframe.contentWindow`. For remote (`entryUrl`) widgets,
  additionally pin `event.origin` to the manifest entry's origin. `srcDoc`
  widgets post from origin `"null"`, so they are validated by source-window
  identity alone.
- **No ambient authority:** a widget can *do* nothing on its own. Every effect is
  a `widget:call` that the host brokers, and the host honors a call **only if the
  capability is in the manifest's grant set**. Ungranted calls get an error
  response, never a silent pass.
- **Resize clamping:** `widget:resize` is clamped (40–2000px) so a hostile widget
  can't grow without bound.

## 4. Manifest

```ts
interface WidgetManifest {
  id: string;
  name: string;
  entryUrl?: string;   // remote bundle; origin pinned for postMessage validation
  srcDoc?:  string;    // inline HTML for first-party / dev widgets
  capabilities: WidgetCapability[];  // the ONLY capabilities the host will honor
  initialHeight?: number;
}
```

A `WidgetDescriptor` binds a manifest to per-render `props` (structured-clonable
JSON). In production the manifest is a backend record (served like skills/MCP
manifests, behind the same admin CRUD); `entryUrl` widgets are fetched from a
pinned origin, `srcDoc` is reserved for trusted first-party widgets.

### Capabilities

Capabilities are coarse, declared up front, and enforced host-side:

| Capability | Grants |
|---|---|
| `read:conversation` | read the current conversation's events/metadata |
| `read:message` | read the message the user is currently viewing |
| `tool:invoke` | ask the host to invoke a **gated** tool — rides the existing approval/audit gate, never bypasses it |
| `ui:resize` | request its own slot height |
| `ui:notify` | surface a toast through the host |

`tool:invoke` is the load-bearing one: a widget never calls the backend directly.
It asks the host, and the host routes through `ToolRegistry.invoke_tool` so
approval, events, audit, and artifact capture all still apply — the same gateway
discipline as MCP tools (see `docs/tooling-skills-mcp-architecture.md` §6).

## 5. Message protocol

All messages are `{ type, ... }` JSON. (Types in `frontend/src/widgets/contract.ts`.)

**Host → widget**
- `widget:init` — `{ widgetId, props, capabilities, theme }`, sent once after the
  widget signals ready.
- `widget:context` — `{ context }`, pushed initially and whenever host context
  changes (e.g. the viewed message).
- `widget:response` — `{ requestId, ok, data | error }`, the reply to a call.

**Widget → host**
- `widget:ready` — posted on load; the widget renders nothing until `widget:init`.
- `widget:resize` — `{ height }`.
- `widget:call` — `{ requestId, capability, method, params }`; the host replies
  with `widget:response`. Rejected if `capability` isn't granted.
- `widget:event` — `{ name, payload }`, fire-and-forget (telemetry/UX signals).

Handshake: `ready` (widget) → `init` (host) → render → `call`/`response` round
trips. The PoC widget exercises the full handshake plus a `read:conversation`
call and its response.

## 6. Proof of concept

| File | Role |
|---|---|
| `frontend/src/widgets/contract.ts` | Types + message protocol + inbound guard |
| `frontend/src/widgets/WidgetSlot.tsx` | Host side: sandboxed iframe + capability-scoped broker |
| `frontend/src/widgets/helloWidget.ts` | A self-contained hello-world widget (iframe `srcDoc`) |
| `frontend/src/widgets/dev.tsx` + `frontend/widget-dev.html` | Dev harness (`npm run dev` → `/widget-dev.html`) |

Verified: the widget renders in the sandbox, receives `init` props, issues a
`read:conversation` call, and shows the host's response — with `tool:invoke`
*denied* because it isn't in the grant set. No console errors.

## 7. Follow-on work (beyond this spike)

1. **Backend `WidgetManifest` store** + admin CRUD (mirror skill/MCP registration,
   admin-gated like `tools.register`).
2. **Timeline integration:** `widget` item kind in `timeline/types.ts` +
   `buildTimeline.ts`; render via `<WidgetSlot>` in `ConversationTimeline`.
3. **`tool:invoke` bridge:** route widget calls to `ToolRegistry.invoke_tool` with
   the conversation's tenant/session, so widget-initiated actions inherit the
   approval gate.
4. **Remote-widget hardening:** CSP `frame-src` allowlist, Subresource-Integrity
   or signed bundles for `entryUrl`, per-widget rate limits on `widget:call`.
5. **Capability UI:** show the user which capabilities a widget holds, the way MCP
   server tools surface their permissions.

## References

- `frontend/src/plugin/contract.ts` (the *other* "plugin" — host-side panel)
- `src/automailic/plugin_api.py` (host-plugin session service)
- `docs/tooling-skills-mcp-architecture.md` §6 (gateway/security discipline)
- `docs/plugin-panel.md` (host-plugin panel design)
