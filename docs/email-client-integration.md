# Email Client Integration

## Overview

Automailic needs to sit inside major email clients as a plugin so users can see real-time agent activity, approve actions, and collaborate with the agent in context alongside their email. The thread panel UI is the primary surface for this interaction.

The key deployment challenge is that email client plugin systems (Outlook add-ins, Gmail add-ons, Thunderbird extensions) require manifests with pre-declared source URLs, which makes it difficult to ship a single plugin binary that points to an arbitrary user-hosted backend. This document describes the integration architecture, the strategies for solving the manifest problem across deployment contexts, and a fallback browser-based mail client that sidesteps plugin limitations entirely.

## Design Goals

- Users should be able to use Automailic inside their existing email client without switching applications.
- The plugin must be able to connect to a user-controlled Automailic backend, whether that's localhost, a self-hosted server, or a managed cloud service.
- Plugin deployment should not require the user to publish their own app to a marketplace or pay for infrastructure beyond their Automailic server.
- The plugin UI must support the full thread panel: event timeline, chat, approval widgets, draft review, secure-input widgets, and automation controls.
- The plugin UI should come from a shared React + Tailwind codebase rather than separate per-host UI rewrites.
- The plugin UI must stay visually flat and compact because sidebar width is scarce and sidebar height is limited too.
- A browser-based mail client with integrated thread panel must exist as a fallback for environments where plugin deployment is impractical.

## The Manifest Problem

### How Plugin Systems Work

Most email client extension frameworks require a manifest that declares:

- The URLs where the plugin's UI assets are served.
- The permissions the plugin requires.
- The contexts in which the plugin appears (message read, compose, etc.).

These manifests are typically:

- Registered with the client platform (Microsoft AppSource, Google Workspace Marketplace, or admin-deployed).
- Validated at install time, with the declared URLs expected to be stable and HTTPS-accessible.

This model assumes the plugin developer controls a fixed set of servers. It does not naturally support the case where every user runs their own backend at a different address.

### Why This Is Hard for Open-Source Self-Hosted Software

- **Outlook Add-ins (Office.js):** The manifest XML declares `SourceLocation` URLs for taskpanes and functions. These must be HTTPS in production. Sideloaded add-ins can use localhost. Admin-deployed add-ins can use an organization's own URLs, but the manifest must be distributed.
- **Gmail Add-ons (Apps Script / Card Service):** Must either use Apps Script (Google-hosted) or declare HTTPS endpoints for add-on actions. No mechanism for user-specified backends without a proxy.
- **Thunderbird Extensions (WebExtension):** More permissive—the extension can include arbitrary JS that connects to any backend. But Thunderbird has a smaller user base.

### The Core Insight

The plugin's declared URL determines where the **shell HTML/JS** is loaded from. But once that shell is loaded, its JavaScript can make fetch/WebSocket calls to any CORS-allowing server. The backend URL does not need to be in the manifest.

This means we can separate the **plugin shell** (a lightweight static page that the manifest points to) from the **Automailic backend** (which the shell connects to at runtime based on user configuration).

## Plugin UI Density Constraints

- Shared plugin surfaces should feel closer to a dense IDE sidebar/chat tool than a roomy web app.
- Horizontal space is precious, and vertical space is also precious once headers, host chrome, and auth banners are accounted for.
- Prefer compact rows, light padding, terse headers, and progressive disclosure over layered cards and large empty states.
- Keep host-specific shell chrome minimal so the shared thread panel consumes the available area.
- Density rules should live in the shared Tailwind/token layer so Outlook, Gmail, Thunderbird, and the browser client do not drift.

## Integration Strategies

### Strategy 1: Thin Shell with User-Configured Backend

The default approach for most deployments.

**How it works:**

1. The plugin manifest points to a static shell page. This shell is either:
   - Hosted on a cheap/free static CDN (GitHub Pages, Cloudflare Pages, Vercel static, etc.) for the project.
   - Bundled locally for sideloaded installs.
2. On first load, the shell presents a configuration step: "Enter your Automailic server URL."
3. The user provides their backend URL (e.g., `https://automailic.mycompany.com` or `http://localhost:3000`).
4. The shell stores this URL in the plugin's local storage (extension storage API or browser localStorage within the plugin iframe).
5. All subsequent loads connect to the user's backend via standard HTTP/WebSocket from the shell's JavaScript.
6. The shell renders the thread panel UI using data fetched from the user's backend.

**Manifest requirements:**

- The manifest declares the shell's static hosting URL (one URL controlled by the project).
- No per-user manifest changes needed.
- The shell's CSP/CORS configuration must allow connections to arbitrary backends (or the user's backend must set appropriate CORS headers).

**Trade-offs:**

- Simple for users: install once, configure backend URL once.
- The static shell host bears minimal load (just serving a small HTML/JS bundle).
- Requires the user's backend to be network-reachable from the client (localhost works for local deployments; a public or VPN-accessible URL for remote).
- The shell itself can be open-source and freely hosted.

### Strategy 2: Local Sideload with Localhost Manifest

For local-only deployments where the user runs Automailic on their own machine.

**How it works:**

1. The Automailic local service starts and serves both the backend API and the plugin shell UI on a local port (e.g., `https://localhost:3000`).
2. A pre-configured manifest file points `SourceLocation` to `https://localhost:3000/plugin`.
3. The user sideloads this manifest into their email client.
4. The plugin loads directly from the local server—no external network calls needed.

**Platform support:**

- **Outlook:** Supports sideloading via manifest file for development/personal use. Works with localhost if using a local HTTPS certificate (self-signed or mkcert).
- **Thunderbird:** Full support for local extensions with no restrictions.
- **Gmail:** Does not support sideloading to arbitrary localhost endpoints. This strategy does not work for Gmail without the thin-shell approach.

**Trade-offs:**

- Maximum privacy: nothing leaves the machine.
- No dependency on external hosting.
- Requires the local service to be running for the plugin to function.
- Requires managing a local TLS certificate for Outlook.
- The Automailic setup agent can automate certificate generation and manifest creation.

### Strategy 3: Organization-Deployed Plugin

For enterprises that manage their own Microsoft 365 or Google Workspace tenants.

**How it works:**

1. The organization hosts the plugin shell on their own infrastructure (or uses the project's static shell).
2. An admin deploys the manifest to all users via the Microsoft 365 admin center or Google Workspace Marketplace (private listing).
3. The manifest may point to the organization's Automailic server directly (since the org controls both the manifest and the server) or use the thin-shell approach with a pre-configured backend URL.

**Trade-offs:**

- Seamless for end users (plugin appears automatically).
- Requires admin involvement for initial deployment.
- Most natural for organizations already managing their own Automailic instance.

### Strategy 4: Browser-Based Mail Client (Fallback)

For environments where plugin deployment is impractical, blocked by policy, or where the user wants a unified experience without fighting plugin systems.

**How it works:**

1. Automailic ships a lightweight web-based mail client that opens in a browser tab.
2. The mail client connects to the user's email via the email server driver (IMAP, Graph API, Gmail API—same drivers used for backend processing).
3. The thread panel is permanently integrated as a first-class part of the UI—not a plugin bolted onto someone else's client.
4. The full Automailic experience is available without any manifest, sideloading, or marketplace submission.

**UI Structure:**

- A standard mail layout: folder/label sidebar, message list, message view.
- The thread panel is always visible alongside the message view (split pane or overlay).
- The mail client is intentionally simple—it's not trying to be a full Outlook/Gmail replacement. It's a workstation for email threads that have active agent conversations.
- Users may continue using their primary email client for general email and switch to the Automailic client for threads under active automation.

**Trade-offs:**

- Zero plugin deployment friction.
- Full control over the UI—no constraints from host client extension APIs.
- Requires the user to use a separate interface for Automailic-managed threads (or use it as their primary client if they prefer).
- Must implement basic mail UI (message list, reading, composing), but this can be minimal.
- The same backend serves both the API for plugins and the browser client.

## Plugin Architecture

Regardless of which strategy delivers the shell, the runtime architecture is the same:

```
┌─────────────────────────────────────────────┐
│  Email Client (Outlook, Gmail, Thunderbird)  │
│                                              │
│  ┌────────────────────────────────────────┐  │
│  │  Plugin Shell (static HTML/JS)         │  │
│  │                                        │  │
│  │  ┌──────────────────────────────────┐  │  │
│  │  │  Thread Panel UI                 │  │  │
│  │  │  - Event timeline                │  │  │
│  │  │  - Chat input                    │  │  │
│  │  │  - Approval widgets              │  │  │
│  │  │  - Draft review                  │  │  │
│  │  │  - Secure-input widgets          │  │  │
│  │  │  - Automation controls           │  │  │
│  │  └──────────────────────────────────┘  │  │
│  │           │                            │  │
│  │           │ HTTP/WebSocket             │  │
│  │           ▼                            │  │
│  └────────────────────────────────────────┘  │
│                                              │
└──────────────────────────────────────────────┘
               │
               ▼
┌──────────────────────────────────┐
│  Automailic Backend               │
│  (localhost or remote server)    │
│                                  │
│  - Conversation API              │
│  - Event stream (WebSocket/SSE)  │
│  - Approval submission           │
│  - Draft management              │
│  - Agent status                  │
│  - Authentication                │
└──────────────────────────────────┘
```

### Shell Responsibilities

The plugin shell is intentionally thin:

- Load and cache the backend URL from local storage.
- Present backend configuration UI on first launch.
- Authenticate with the backend (session token, OAuth relay, etc.).
- Render the thread panel UI using data from the backend.
- Reuse the shared React thread-panel package and Tailwind token layer rather than introducing host-specific widget forks.
- Subscribe to real-time event updates via the SSE conversation stream (see [Real-Time Updates](#real-time-updates)).
- Relay the current email context (selected message ID, thread ID) from the host client's extension API to the backend so it can identify the relevant conversation.

### Backend API Surface (Plugin-Facing)

> Verified against `src/automailic/api/app.py` (as of 2026-06-25). These are the routes that actually
> exist. (Earlier drafts of this doc listed a `WS .../stream`, a `.../drafts`, and a `/api/plugin/status`
> route — none of those exist; see the notes below for what replaces them.)

**Discovery & authentication**

```
GET  /api/plugin/info                        → plugin capabilities + supported auth methods
GET  /api/plugin/auth/start?provider={p}     → recommended auth methods + authorization URL
POST /api/plugin/session                     → exchange credentials for a plugin session token
GET  /api/plugin/session/validate            → validate the current session token
```

**Context resolution** (map the host client's selected message to a conversation)

```
GET  /api/plugin/context?message_id={id}      → ConversationSummary | null for the selected message
POST /api/plugin/context/create               → create/attach a conversation for a message
GET  /api/plugin/badge                        → unread / pending-approval counts for the badge
GET  /api/plugin/recent?mailbox_id=&limit=    → recent conversations for the account
```

**Conversation read**

```
GET  /api/plugin/conversations/{id}           → ConversationSummary
GET  /api/plugin/conversations/{id}/events    → { events: Event[] } (poll/backfill)
```

**Conversation actions**

```
POST /api/plugin/conversations/{id}/chat      → submit a user message
POST /api/plugin/conversations/{id}/start     → manually start the agent
POST /api/plugin/conversations/{id}/view      → mark viewed (drives read state)
POST /api/plugin/conversations/{id}/approve   → approve a pending action
POST /api/plugin/conversations/{id}/deny      → deny a pending action
POST /api/plugin/quick-action                 → run a one-tap quick action
```

Notes on the previously-documented (non-existent) routes:
- **Real-time stream:** there is no plugin-specific WebSocket. Real-time events come from the shared
  SSE endpoint `GET /api/conversations/{id}/events/stream` (send `X-Tenant-Id`; resume with
  `?after_sequence={seq}`). See [Real-Time Updates](#real-time-updates).
- **Drafts:** there is no `.../drafts` route. Drafts arrive as `email.draft_*` events in the conversation
  event stream (see [event-schema.md](event-schema.md)).
- **Status/health:** there is no `/api/plugin/status`. Use `GET /api/plugin/info` for capabilities and
  `GET /api/plugin/session/validate` for connection/session health.

### Host Client Context Bridge

Each email client provides different APIs for the plugin to discover what the user is currently viewing:

- **Outlook (Office.js):** `Office.context.mailbox.item` provides the selected message's `internetMessageId`, subject, sender, and item ID.
- **Gmail (Add-on API):** The contextual trigger provides message ID and thread ID.
- **Thunderbird (WebExtension):** `messenger.messageDisplay.getDisplayedMessage()` provides full message details.
- **Browser client:** The application itself controls navigation, so context is always known.

The shell includes a small adapter per host platform that extracts the current message context and passes it to the thread panel UI. This is the only host-specific code in the plugin.

## Authentication Between Plugin and Backend

### Local Deployment

- The backend runs on localhost; the plugin connects without network auth.
- A local session token or shared secret may be used to prevent other local processes from accessing the API.
- The setup agent generates this token on first run and the plugin stores it.

### Remote Deployment

- The plugin authenticates with the backend via OAuth, API key, or session token.
- The configuration flow (Strategy 1) may include a login step after entering the backend URL.
- The backend issues a session token stored in plugin local storage.
- Token refresh must be handled transparently.

### Enterprise / SSO

- The plugin may leverage the host platform's existing auth (e.g., the Outlook add-in gets an SSO token via `Office.auth.getAccessToken()` which the backend can validate).
- This avoids a separate login step for organization-deployed plugins.

## Real-Time Updates

The plugin must reflect agent activity in real time:

- New events (tool calls, agent messages, approval requests) should appear in the timeline within seconds of occurring on the backend.
- The implemented transport is **Server-Sent Events**: `GET /api/conversations/{id}/events/stream`
  (`text/event-stream`). Send `X-Tenant-Id`; each frame carries an `id:` (the event `sequence`), so a
  reconnect resumes with `?after_sequence={lastSeq}` and only newer events are replayed. The browser
  client implements exactly this (see `frontend/src/lib/realtime.ts`).
- If SSE is unavailable (restrictive proxy), the shell may fall back to polling
  `GET /api/plugin/conversations/{id}/events` with a visible "live updates unavailable" indicator.
- WebSocket is used elsewhere for the agentic search stream (`/api/search/{id}/stream`) but is **not**
  the conversation-event transport.

## Offline and Disconnected Behavior

- If the backend is unreachable, the plugin should display the last-known conversation state with a clear disconnection indicator.
- User messages and approval decisions entered while disconnected should be queued and submitted on reconnect.
- The plugin should not block the host email client's functionality when disconnected.

## Browser Mail Client Details

### Scope

The browser mail client is intentionally minimal. It must support:

- Connecting to one or more mailboxes via the email server driver.
- Listing messages by folder, label, or conversation.
- Displaying individual messages (headers, body, attachments).
- Composing and replying to messages.
- Permanently displaying the thread panel alongside the message view.
- All thread panel features: timeline, chat, approvals, drafts, secure-input, automation controls.

It does not need to support:

- Advanced mail management (complex filter UI, migration tools, bulk operations).
- Calendar, contacts, or other PIM features beyond what the agent provides.
- Offline operation (it's a live connection to the backend).

### When to Use It

- The user cannot or does not want to install a plugin in their existing email client.
- The organization's email client policies block third-party add-ins.
- The user prefers a unified Automailic-native experience.
- Development and testing of Automailic without needing a full email client setup.
- Demonstrations and onboarding.

### Implementation Notes

- The browser client and the plugin shell share the same thread panel component—they are the same UI code, just hosted differently.
- The browser client adds a mail navigation layer (folder list, message list, message reader, composer) around the shared thread panel.
- The mail navigation layer uses the same email server driver API that the backend uses, exposed through the backend API.
- This means the browser client does not directly speak IMAP—it goes through the backend, which maintains the email server connection.

## Platform-Specific Notes

### Outlook (Office Add-in)

- Manifest format: XML (classic) or JSON (unified manifest, newer).
- Deployment: sideload (local dev), admin-deployed (org), or AppSource (public).
- The taskpane can load any HTTPS URL. Localhost allowed when sideloaded.
- `Office.js` provides access to the current item, user identity (SSO), and basic mail actions.
- The add-in runs in a sandboxed webview; standard web APIs are available.
- CORS from the webview to the user's backend must be configured on the backend.

### Gmail (Google Workspace Add-on)

- Manifest format: Apps Script manifest or add-on deployment descriptor.
- Deployment: private (org) or public (Marketplace).
- The add-on UI is rendered via Google's Card Service—limited to predefined widgets unless using an HTTPS iframe card.
- HTTPS iframe cards allow embedding arbitrary web content, which enables the thin-shell approach.
- Push notifications for new mail can trigger server-side processing; the UI card refreshes on user interaction.
- More constrained than Outlook; the thin-shell-in-iframe approach is essential.

### Thunderbird (WebExtension / MailExtension)

- Manifest format: `manifest.json` (standard WebExtension with mail-specific APIs).
- Deployment: self-hosted XPI or addons.thunderbird.net.
- Full access to message content, folders, and compose via `messenger.*` APIs.
- No restrictions on connecting to localhost or arbitrary backends.
- The most permissive platform; both local and remote deployments are straightforward.
- Can bundle the full shell and connect to any configured backend without a proxy.

### Apple Mail (MailKit Plugin)

- Apple has deprecated traditional Mail.app plugins in favor of MailKit extensions.
- MailKit extensions are extremely limited: message actions, compose actions, content blocking. No persistent side panel.
- Automailic cannot realistically embed a thread panel in Apple Mail via MailKit.
- Users on Apple Mail should use the browser-based client or an alternative mail client.

## Deployment Decision Matrix

| Context | Recommended Strategy |
|---------|---------------------|
| Local dev / personal use | Sideloaded manifest → localhost |
| Self-hosted server, Outlook org | Admin-deployed manifest, thin shell pointing to org server |
| Self-hosted server, Gmail org | Thin shell in iframe card, private add-on deployment |
| Self-hosted server, Thunderbird | Self-hosted XPI, direct backend connection |
| No plugin possible / Apple Mail | Browser-based mail client |
| Managed cloud service | Published plugin (thin shell) with user-configured backend on first launch |
| Demo / onboarding | Browser-based mail client |

## Shared UI Component

> The plugin-specific design of this shared panel — the per-host `HostAdapter`
> (auth + navigation), the vertical single-column layout, and the collapsed
> email-as-event-line rendering — is specified in [plugin-panel.md](plugin-panel.md).

The thread panel is a single component that works in all contexts:

- Embedded in an Outlook taskpane.
- Embedded in a Gmail iframe card.
- Embedded in a Thunderbird sidebar.
- Embedded in the browser mail client.

It must be:

- Framework-agnostic or use a lightweight framework that works in all webview environments.
- Responsive to different panel widths (narrow sidebar in Outlook, wider pane in browser client).
- Functional without any host-client-specific APIs—all data comes from the backend API.
- Enhanced with host-client context when available (e.g., knowing which message is selected).

The only per-platform code is the thin context bridge that extracts the current message identifier from the host client's extension API.

## Security Considerations

- The plugin shell must validate the backend URL to prevent open-redirect attacks (user-configured URLs should be HTTPS in production, with a localhost exception for local deployments).
- Backend CORS policy must be restrictive: allow the known shell origins and the browser client origin, not `*`.
- Session tokens stored in plugin local storage must be scoped and rotatable.
- The plugin must not expose backend API endpoints or tokens to other scripts running in the email client.
- The browser client must use standard web security practices (CSRF protection, secure cookies or token auth, CSP headers).

## Summary

The integration approach separates the **plugin shell** (a thin static page declared in the manifest) from the **backend** (user-controlled, arbitrarily located). This lets a single published plugin work for all users regardless of where their Automailic instance runs. For environments where plugin deployment is blocked or impractical, the browser-based mail client provides a zero-friction alternative with the thread panel as a native, permanent feature rather than a bolted-on add-in.