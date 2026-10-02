# Conversation Lifecycle & Identity Resolution

## Overview

A conversation in Automailic is the binding between an email thread and a parallel agent session. This document specifies how conversations are identified, created, linked to email threads, and how they transition through their lifecycle. It also defines the identity resolution algorithm that computes conversation membership from email headers.

## Identity Model

### Canonical Identifiers

| Identifier | Source | Purpose |
|-----------|--------|---------|
| **Message-ID** | Email `Message-ID` header | Uniquely identifies a single email message. The atomic key. |
| **Conversation-ID** | Computed by Automailic | Groups messages into a logical thread. Not an email header. |
| **Thread-ID** | Conversation-ID alias | Same as Conversation-ID (used interchangeably in the UI). |

### Message-ID as the Atomic Key

Every email has a globally unique `Message-ID` header assigned by the sending mail server. This is the only truly reliable identifier across all email providers and is the foundation of Automailic' identity model.

```
Message-ID: <abc123@mail.example.com>
```

- Automailic stores messages keyed by their Message-ID.
- All internal references to "a message" use the Message-ID.
- If a provider uses a different internal ID (Gmail's hex IDs, Graph's base64 IDs), the email driver maps them to Message-IDs.

### Conversation-ID Computation

Conversation-ID is computed from the `In-Reply-To` and `References` headers that form the reply chain. It is NOT a header that exists in the emails themselves—it's an internal Automailic concept.

**Algorithm:**

```python
def compute_conversation_id(message) -> str:
    """
    Walk the reference chain to find the root message,
    then use the root's Message-ID as the Conversation-ID.
    """
    references = message.references  # List of Message-IDs from References header
    in_reply_to = message.in_reply_to  # Single Message-ID from In-Reply-To header

    if references:
        # The first entry in References is the thread root (per RFC 2822)
        root_message_id = references[0]
    elif in_reply_to:
        # Fall back: look up In-Reply-To in our store
        parent = message_store.get(in_reply_to)
        if parent:
            return parent.conversation_id  # Inherit from parent
        else:
            # Parent not in our store; In-Reply-To IS the root as far as we know
            root_message_id = in_reply_to
    else:
        # No references, no in-reply-to: this message IS a new thread root
        root_message_id = message.message_id

    return derive_conversation_id(root_message_id)


def derive_conversation_id(root_message_id: str) -> str:
    """
    Deterministic derivation from root Message-ID.
    Using a hash ensures consistent length and format.
    """
    return "conv_" + sha256(root_message_id).hex()[:24]
```

**Key properties:**
- Deterministic: the same message always resolves to the same conversation.
- Stable: once a conversation is created, its ID never changes.
- Consistent: all parties seeing the same References header compute the same root.

## Identity Resolution: Edge Cases

### Broken Reference Chains

**Problem:** A reply arrives with `In-Reply-To` pointing to a message we've never seen.

**Resolution:**
1. Store the orphan with a provisional Conversation-ID derived from the unknown In-Reply-To.
2. If/when the referenced message arrives later, verify the conversation assignment.
3. Since we derive from the root (first in References), and References typically includes the full chain, this is rare when the References header is present.

### Missing Headers

**Problem:** Some email clients strip or malform `In-Reply-To` and `References` (common with some mobile clients and mailing lists).

**Resolution (fallback heuristics, in order):**
1. Check `References` header — most reliable, use first entry as root.
2. Check `In-Reply-To` header — look up parent in store, inherit its conversation.
3. Subject-based matching — if subject matches `Re: <known subject>` or `Fwd: <known subject>` from the same participants, consider it part of that thread.
4. Provider thread ID — some providers (Gmail's `X-GM-THRID`, Graph's `conversationId`) provide their own threading. Use as a secondary signal.
5. Treat as new conversation — if no linkage can be established.

Heuristic matches (steps 3-4) are flagged with lower confidence and may surface a system note in the thread UI.

### Forwarded Messages

**Problem:** A forwarded message starts a new reply chain but references the original.

**Resolution:**
- If the forward creates a new `Message-ID` with no `In-Reply-To` to the original thread, it starts a new conversation (correct behavior—forwards are new threads).
- If the recipient replies to the forward, their reply chains off the forward's Message-ID, forming a new conversation rooted at the forward.
- The original thread and the forward-spawned thread are separate conversations. The agent can detect the relationship through content analysis but they're tracked independently.

### Mailing Lists and CC Expansions

**Problem:** Mailing lists may rewrite Message-IDs or inject their own headers. CC'd recipients cause the same message to appear in multiple mailboxes.

**Resolution:**
- Deduplication by Message-ID: if a message with the same Message-ID arrives through multiple paths, it's stored once.
- Mailing list headers (`List-ID`, `List-Post`) are preserved in metadata but don't affect conversation resolution.
- If a list rewrites Message-ID (rare but possible), the original Message-ID in the `References` chain still links correctly.

### Thread Splits

**Problem:** Someone replies to a message in the middle of a thread with a new subject, intending to start a side conversation.

**Resolution:**
- Email standards say the References header still links back to the original root, so technically it's the same thread.
- Automailic follows the RFC: same References chain = same conversation.
- Users can manually split a conversation if needed (creates a new Conversation-ID for subsequent messages matching a split rule).

### Thread Merges

**Problem:** Two separate threads need to be treated as one conversation (e.g., someone replies to the wrong thread about the same topic).

**Resolution:**
- Automailic does not automatically merge threads (too risky).
- Users can manually merge: one conversation becomes the primary, the other's events are migrated (re-sequenced) into the primary.
- Merged conversations keep both root Message-IDs as aliases that resolve to the same Conversation-ID.

## Conversation State Machine

```
                   ┌─────────────────────────────────────────┐
                   │                                         │
                   ▼                                         │
┌──────────┐   ┌──────┐   ┌────────┐   ┌───────────┐   ┌───────────┐
│  created │──▶│active│──▶│ paused │──▶│ completed │──▶│ archived  │
└──────────┘   └──────┘   └────────┘   └───────────┘   └───────────┘
                   │            │              │
                   │            │              │
                   │            └──────────────┘──── can reactivate ──▶ active
                   │                           
                   └──── can go directly to completed
```

### States

#### `created`

- A new email arrived that doesn't belong to any existing conversation.
- Conversation record is created with its computed Conversation-ID.
- Transitions to `active` immediately (or remains in `created` briefly if rules evaluation is pending).

#### `active`

- The conversation has ongoing activity: new emails, pending agent work, or user interaction.
- The agent can be woken for this conversation.
- Events are actively appended.
- **Entry conditions:** New email received, user sends chat message, rule triggers activation.
- **Transitions to:** `paused` (user request or inactivity), `completed` (goal met or user closes).

#### `paused`

- The conversation is temporarily inactive. No agent runs will trigger unless explicitly resumed.
- New emails arriving in this thread will auto-resume it (transition back to `active`).
- **Entry conditions:** User pauses, inactivity timeout (configurable), rule triggers pause.
- **Transitions to:** `active` (new email, user resumes, rule triggers), `completed` (user closes while paused).

#### `completed`

- The conversation is finished. No further agent work expected.
- New emails arriving in this thread will reactivate it (transition back to `active`).
- **Entry conditions:** User marks complete, agent determines goal is met (with user confirmation), configured completion rule fires.
- **Transitions to:** `active` (new email arrives—thread reopens), `archived` (retention policy or user action).

#### `archived`

- The conversation is cold-stored. Event stream may be moved to cheaper storage.
- Still queryable but not expected to reactivate.
- New emails in this thread create a new active conversation referencing the archived one.
- **Entry conditions:** Retention policy, user archives, admin action.
- **Transitions to:** `active` (manual unarchive only—new emails create new conversations).

### Inactivity Rules

Configurable per-tenant or per-rule:

```yaml
inactivity:
  pause_after: 7d         # Pause active conversations after 7 days of no activity
  complete_after: 30d     # Complete paused conversations after 30 days
  archive_after: 90d      # Archive completed conversations after 90 days
```

## Conversation Record

> The implemented model is `ConversationRecord` in `src/automailic/domain.py`; the fields below are
> illustrative. Note one detail that's easy to get wrong: **there is no top-level `conversation_type`
> field.** A conversation's *kind* is stored in `metadata["conversation_type"]` and read via the
> `conversation_type_of(conversation)` helper — e.g. the ephemeral agentic-search conversation kind
> (see [agentic-search.md](agentic-search.md)). Email threads simply leave it unset.

```python
class Conversation:
    id: str                         # Conversation-ID (computed from root Message-ID)
    tenant_id: str
    mailbox_id: str
    state: "created" | "active" | "paused" | "completed" | "archived"
    automation_mode: "manual" | "assisted" | "automated"
    
    # Identity
    root_message_id: str            # The thread root's Message-ID
    subject: str                    # Subject line (from root or most recent)
    
    # Participants
    participants: list[str]         # All email addresses that have participated
    primary_contact: str | None     # Main external party (if identifiable)
    
    # Agent state
    current_agent_run_id: str | None    # If an agent is currently executing
    pending_approvals: int              # Count of unresolved approvals
    last_agent_run_at: datetime | None
    
    # Lifecycle
    created_at: datetime
    last_activity_at: datetime
    paused_at: datetime | None
    completed_at: datetime | None
    archived_at: datetime | None
    
    # Metadata
    labels: list[str]
    rules_applied: list[str]        # Rule IDs currently affecting this conversation
    active_tools: list[str]         # Tool IDs currently enabled
    active_skills: list[str]        # Skill IDs currently active
    event_count: int                # Total events in the stream
    message_count: int              # Email messages in the thread
```

## Conversation Creation Flow

```
New email arrives (via driver push or poll)
    │
    ├── Extract Message-ID, In-Reply-To, References
    │
    ├── Compute Conversation-ID (identity resolution algorithm)
    │
    ├── Look up existing conversation by Conversation-ID
    │
    ├── IF exists:
    │       ├── Append email.received event
    │       ├── Update last_activity_at
    │       ├── If paused/completed → transition to active
    │       └── Wake agent if automation_mode != manual
    │
    └── IF not exists:
            ├── Create Conversation record (state: created → active)
            ├── Append system.conversation_created event
            ├── Append email.received event
            ├── Evaluate rules for initial configuration
            ├── Apply matched rule effects (mode, tools, context, prompts)
            └── Wake agent if automation_mode != manual
```

## Agent Wake-Up Triggers

The agent for a conversation is woken (a new agent run is started) when:

| Trigger | Condition |
|---------|-----------|
| New email | A new `email.received` event is appended AND mode ≠ `manual` |
| User chat | A `chat.user` event is appended (always triggers, even in manual) |
| Approval resolved | An `approval.granted` or `approval.modified` event unblocks a pending action |
| Scheduled | A time-based rule fires for this conversation |
| Rule-forced | A rule triggers a forced tool execution |
| Manual invoke | User explicitly asks the agent to run (even in manual mode) |

The agent is NOT woken for:
- System events (lock, notes, mode changes).
- Email actions performed by the user directly (flag, move, archive).
- Events in `paused` conversations (unless the event also triggers a resume).

### Turns in different conversations run side by side

A turn can take minutes, so nothing that wakes one waits for it to finish:

- **Chat** (`POST .../chat`, in the web app, the Outlook panel and search) answers as soon as the
  message is stored. The reply streams in over the conversation's event stream. The web app's
  Send button tracks each conversation separately.
- **Arriving mail.** The mail watcher stores each message and moves on to the next. The turn it
  wakes runs in the background. A program's `move:` for that message happens after the turn,
  so the turn works on the message where it arrived. Microsoft Graph's item `id` for a message
  changes when it moves; its Message-ID header (`internetMessageId`) never does. Any later call
  whose stored id has gone stale finds the message again by that header (see
  [email-server-integration.md](email-server-integration.md)).
- **Startup.** Turns owed after a crash (durable-wake reconciliation) run in the background too.

Turns woken by mail and at startup share `AUTOMAILIC_MAIL_AGENT_CONCURRENCY` slots (default 3), so
a burst of mail or a backlog doesn't start dozens of model runs at once. A person's own chat never
waits for a slot. One conversation still runs one turn at a time: its lock queues a second trigger
until the first turn ends.

Approvals are the exception: `POST .../approve` still returns after the resumed turn. That's so the
approval queue can report what happened ("Sent to …"). The queue hides each decided item at once,
so the next one can be approved in the meantime.

## Multi-Mailbox Conversations

When a user has multiple mailboxes connected:

- A conversation belongs to the mailbox that received the root message.
- If the same thread is visible in multiple mailboxes (e.g., user CC'd on their work and personal), the Message-ID deduplication ensures only one conversation exists.
- The conversation is associated with whichever mailbox ingested it first.
- Cross-mailbox visibility can be configured (but is not default—mailboxes are separate by default).

## Relationship to Other Documents

- **Event schema:** Defines all event types that appear in a conversation's stream.
- **Persistence spec:** The driver interface for storing conversations and their events.
- **Agentic execution:** The agent runtime that operates within a conversation's lifecycle.
- **Rules engine:** Determines initial and ongoing configuration per conversation.
- **Email server integration:** The driver that delivers messages and maps provider IDs to Message-IDs.
- **Thread UI:** Renders the conversation's event stream as a visual timeline.
