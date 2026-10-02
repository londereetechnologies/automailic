# Thread UI Specification

## Overview

The thread UI is the primary user-facing surface of Automailic. It is a chat-style timeline that displays the full history of an agent conversation alongside an email thread, with interactive widgets for controlling automation, approving actions, reviewing drafts, and collaborating with the agent.

Beyond its role in email-thread automation, the thread UI also serves as the universal interface for administrative and configuration tasks: setting up integrations, managing rules, crafting prompts, configuring tool stacks, and initializing the system. Any interaction between a user and an Automailic agent happens through a thread.

The thread UI is a shared component embedded in email client plugins, the browser-based mail client, and standalone configuration surfaces.

## Design Principles

- The timeline is a single scrollable stream of events rendered as chat bubbles or widgets.
- Text-based turns (user chat, agent responses) render as standard chat messages.
- Structured events (email arrivals, tool calls, approvals, drafts, system notes) render as specialized interactive widgets.
- The underlying persisted data is native events; the UI projects them into visual representations.
- The same component works in narrow plugin sidebars and wider standalone panels.
- The shared implementation should be React-based and styled through a shared Tailwind token layer.
- Narrow plugin hosts are the primary density constraint: horizontal space is scarce, vertical space is also limited, and the UI must remain flat and compact.
- Real-time: new events stream in as they occur on the backend.
- The thread UI is both the operational interface and the audit log—the same surface the user works in is where they review what happened.

## Compact Sidebar Discipline

- Treat plugin sidebars like dense IDE chat panels rather than roomy web dashboards.
- Keep outer margins light and avoid stacking multiple layers of decorative cards.
- Prefer a single strong hierarchy with compact rows, thin separators, and small but legible labels.
- Collapse secondary metadata, verbose arguments, and advanced controls behind disclosure affordances by default.
- Fixed chrome should stay minimal so the timeline and chat input keep most of the available height.

## Timeline Structure

### Event Types and Their Renderings

Each native `ConversationEvent` maps to a visual widget type in the timeline:

#### Email Received

- **Appearance:** A compact card showing sender, subject, timestamp, and a snippet of exclusive content.
- **Interaction:** Click to expand and view the full rendered body. If in a plugin context, a secondary action navigates the host email client to that message.
- **Indicators:** Unread badge if the agent has not yet processed it. Attachment count if applicable.

#### Email Sent

- **Appearance:** A card similar to email-received but styled as outbound, showing recipients and subject.
- **Interaction:** Click to view the full sent content. Shows whether it was sent autonomously, on approval, or manually by the user.
- **Indicators:** Status badge (sent, failed, pending).

#### User Chat Message

- **Appearance:** Standard chat bubble aligned to the user side.
- **Interaction:** None beyond text selection/copy. Represents a direct instruction or question from the user to the agent.

#### Agent Response

- **Appearance:** Standard chat bubble aligned to the agent side. May include formatted text, lists, or structured summaries.
- **Interaction:** Text selection/copy. May include inline references to other events that can be clicked.

#### Tool Call

- **Appearance:** A structured widget showing:
  - Tool name and category.
  - Arguments (expandable if complex).
  - Execution status: pending, running, completed, failed, blocked (awaiting approval).
  - Result summary (expandable for full output).
- **Interaction:**
  - If pending approval: approve, deny, or modify buttons.
  - If completed: expand to inspect full input/output.
  - If failed: shows error details and retry option if applicable.
- **Indicators:** Status icon (spinner, checkmark, warning, lock).

#### Approval Request

- **Appearance:** A prominent action card with:
  - Description of what the agent wants to do and why.
  - The target action (tool call, send email, create event, etc.).
  - Approve, deny, and modify controls.
- **Interaction:** The user approves, denies, or modifies. Modification may open an editor or parameter adjustment UI.
- **Indicators:** Urgency level, time-sensitivity if applicable.

#### Approval Decision

- **Appearance:** A compact record showing what was decided (approved, denied, modified) and when.
- **Interaction:** Click to see the associated request and any modification details.

#### Draft Artifact

- **Appearance:** A draft card showing:
  - Draft type (reply, quote, summary, etc.).
  - Preview of content.
  - Action buttons: edit, copy, approve and send, discard.
- **Interaction:**
  - Edit opens an inline or modal editor.
  - Copy puts the content on the clipboard (for when the system cannot send on the user's behalf).
  - Approve and send submits for delivery (if policy allows).
  - Discard removes the draft and notifies the agent.
- **Indicators:** Draft version number if multiple iterations exist.

#### Reasoning Checkpoint

- **Appearance:** A collapsible system note showing the agent's plan summary or reasoning at a point in time.
- **Interaction:** Expand to read the full reasoning. Useful for audit and understanding why subsequent actions were taken.
- **Indicators:** Timestamp, associated trigger event.

#### System Note

- **Appearance:** A small inline annotation for system-level events: lock acquired, rule matched, behavior profile applied, pre-start hook executed, automation mode changed.
- **Interaction:** Expand for details. These are mostly relevant for debugging and audit.
- **Indicators:** Category icon.

#### Secure Input Request

- **Appearance:** An interactive form widget inline in the timeline, requesting a sensitive value (API key, password, connection string).
- **Interaction:** The user types into the widget's secure input field. The value is sent directly to the backend's secrets store, never to the agent or event log.
- **Indicators:** Shows whether the value was provided or declined, without revealing the value itself.

### Timeline Ordering

- Events are displayed in chronological order (oldest at top, newest at bottom, scrolled to bottom).
- New events append at the bottom with a smooth scroll or "new events" indicator if the user has scrolled up.
- Grouped events (e.g., a tool call and its immediate result) may be visually clustered but remain individually addressable.

### Filtering and Focusing

- The timeline may support filters to show only certain event types (e.g., "show only emails and agent responses" or "show only pending approvals").
- A "pending actions" view should surface all unresolved approval requests and blocked tool calls across the conversation.
- Search within the timeline should be supported for long conversations.

## Chat Input

### Composing Messages to the Agent

- A text input area at the bottom of the timeline, similar to any chat application.
- Supports multi-line input.
- May support markdown formatting.
- Pressing send appends a user-chat event to the conversation and triggers an agent wake-up if not already running.

### Quick Actions

- The input area may include quick-action buttons for common operations:
  - "Summarize this thread"
  - "Draft a reply"
  - "What should I do next?"
  - "Pause automation"
- Quick actions are configurable per behavior profile or rule.

## Automation Controls

### Mode Indicator and Toggle

- The thread UI shows the current automation mode (manual, assisted, automated) prominently.
- The user can switch modes from the panel.
- Switching to a higher automation level may trigger a confirmation.
- Switching to a lower level takes effect immediately.

### Rule Refinement Controls

- After observing agent behavior in a thread, the user should be able to adjust rules directly from the panel:
  - "Always allow this tool for this sender."
  - "Never auto-send to this domain."
  - "Use this prompt for threads like this."
- These controls emit rule-change events that are processed by the rules engine.
- They appear contextually (e.g., after a tool call is approved, offer to create an "always allow" rule).

## Administrative and Configuration Use

The thread UI is not limited to email conversations. It is also the interface for:

### System Setup

- The setup agent conversation (configuring database, email provider, model provider) runs in a thread UI.
- Secure-input widgets collect credentials.
- The agent's progress through setup phases is visible as timeline events.

### Rule Management

- A dedicated agent conversation (or a panel within the configuration UI) lets users create, edit, and test rules.
- The agent can propose rule configurations based on observed patterns.
- Rules are displayed as structured widgets that can be edited inline.

### Prompt Crafting

- Users can iterate on prompts through a thread conversation with a prompt-tuning agent.
- The agent can test prompts against sample emails and show expected behavior.
- Approved prompts are saved to behavior profiles.

### Tool Stack Configuration

- Adding tools, skills, or MCP servers happens through a configuration thread.
- The agent validates connections, tests tool availability, and confirms registration.
- Tool definitions are displayed as inspectable widgets.

### Agent Management

- Starting, stopping, and inspecting running agents is done through administrative threads.
- Agent health, active conversations, and error states are visible.

## Integration Contexts

### Plugin Sidebar (Narrow)

> **Plugin surface override:** inside a mail-client plugin the host already
> displays the email body, so email events render as compact one-line markers
> rather than the expandable cards described above. The vertical layout, the
> email-line rendering, and the per-host adapter are specified in
> [plugin-panel.md](plugin-panel.md), which supersedes this section for the
> plugin surface.

- Width is constrained (typically 300-400px in Outlook, similar in Gmail).
- Widgets must be responsive: collapse details, use expandable sections, stack vertically.
- The chat input remains fixed at the bottom.
- Complex editors (draft editing, rule configuration) may open as overlays or modal panels.
- Use compact spacing and light gutters so scarce sidebar width is spent on content rather than chrome.
- Avoid card-in-card nesting unless a stateful approval or draft interaction truly requires it.
- Keep header bars, banners, and empty states short so vertical space remains available for the timeline.

### Browser Mail Client (Wide)

- The thread panel shares the viewport with the message view.
- More horizontal space allows side-by-side details (e.g., draft preview next to original email).
- Full-width editors can be inline rather than modal.

### Standalone Configuration

- When used for setup or admin tasks, the thread UI may occupy the full viewport.
- No email context is needed; the conversation is self-contained.

## Real-Time Behavior

- The thread UI maintains a WebSocket or SSE connection to the backend for the active conversation.
- New events are pushed and rendered immediately.
- Agent "thinking" state is represented by a typing indicator or progress animation.
- Long-running tool calls show a progress indicator with elapsed time.
- If the connection drops, a banner indicates disconnection and queues local user actions for replay on reconnect.

## Accessibility and Interaction

- All widgets must be keyboard-navigable.
- Approval actions must be accessible without a mouse.
- Screen readers should announce new events.
- The timeline must support reduced-motion preferences for animations.
- Color coding must not be the sole indicator of state (icons and labels supplement color).

## State Indicators

The thread UI should clearly communicate:

- **Agent status:** idle, thinking, executing tool, waiting for approval, paused, errored.
- **Conversation status:** active, paused, completed, blocked.
- **Pending count:** number of unresolved approval requests or blocked actions.
- **Automation mode:** manual, assisted, automated (with visual distinction).
- **Connection status:** connected, reconnecting, disconnected.

## Data Flow

```
Backend (persisted events)
    │
    ├── Initial load: GET events for conversation
    │
    ├── Real-time: WebSocket/SSE pushes new events
    │
    ▼
Thread UI Component
    │
    ├── Projects events into widget renderings
    │
    ├── Renders timeline
    │
    ├── Handles user interactions (chat, approvals, edits)
    │
    ├── Submits user actions to backend API
    │
    ▼
Backend (processes user actions, appends events, wakes agent)
```

## Theming and Customization

- The thread UI should support light and dark themes, inheriting from the host email client's theme when possible.
- Widget styling should be consistent but adaptable to different host environments.
- Branding customization (logo, accent color) may be configurable per tenant.
- Information density should be adjustable (compact vs. comfortable spacing).