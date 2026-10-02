# Email Server Integration Driver Specification

> **Canonical interface:** the implemented driver contract is the `EmailDriver` Protocol in
> `src/automailic/email.py`. The signatures in this document are deliberately **protocol-agnostic
> pseudo-code** for implementers writing drivers in any language — the method *names* below are
> illustrative groupings, not the exact Python names. Where this doc named methods that have no
> counterpart in `EmailDriver` (e.g. a get-by-client-id lookup), they have been removed. The real
> Python method names for the most-used operations: `connect`/`disconnect`/`is_connected`/`reconnect`,
> `get_message`/`list_messages`/`search_messages`, `get_message_body`/`get_attachment`/`get_message_headers`,
> `send_message`/`send_reply`, `create_draft`/`create_reply`/`create_forward`/`update_draft`/`delete_draft`/`send_draft`,
> `list_folders`/`list_labels`, `set_flags`/`get_flags`, `move_message`/`archive_message`/`delete_message`,
> `watch`/`poll`/`poll_changes`/`stop_watch`, `get_capabilities`.

## Overview

The email server integration layer is responsible for connecting Automailic to one or more email backends: reading messages, sending replies, monitoring for new mail, resolving message metadata, and exposing email-specific capabilities to the rest of the system. It is implemented as a pluggable driver so that different email providers, protocols, and client APIs can be supported without changing core orchestration logic.

This document specifies the driver interface contract, the capabilities a driver must (and may optionally) expose, how authentication and security are handled, how event delivery works, and guidance for implementers writing new drivers.

## Design Goals

- A single stable interface that the orchestrator, agent runtime, and rendering layer program against.
- Protocol-agnostic: the same core code should work whether the backend is IMAP/SMTP, Microsoft Graph, Gmail API, or a custom bridge.
- Supports both polling and push-based event delivery depending on what the backend offers.
- Handles authentication through pluggable credential providers (OAuth, app passwords, service accounts) without leaking secrets into agent context.
- Allows drivers to expose optional native capabilities (e.g., client-native threading, label management, rich search) while preserving the canonical portable model.
- Downstream users must be able to implement their own driver for unsupported providers.

## Driver Interface

The email driver is a single object or module that implements the following interface groups. Method signatures below are illustrative (language-agnostic pseudo-signatures); actual implementations will conform to the host language's idioms.

### Connection Lifecycle

```
driver.connect(config, credentials) → Connection
driver.disconnect(connection) → void
driver.healthCheck(connection) → { ok: boolean, details?: string }
```

- `config` includes provider-specific settings (host, port, tenant, mailbox identifier, etc.).
- `credentials` are injected by the secrets store, never passed through agent context.
- Drivers must support reconnection after transient failures.

### Mailbox Enumeration

```
mailboxes.list(connection) → Mailbox[]
mailboxes.get(connection, mailboxId) → Mailbox
```

A `Mailbox` includes at minimum: an identifier, display name, email address, and supported capabilities.

### Message Retrieval

```
messages.get(connection, mailboxId, messageId) → RawMessage | null
messages.list(connection, mailboxId, opts?) → RawMessage[]
messages.search(connection, mailboxId, query) → RawMessage[]
```

Messages are addressed by their provider message id (the `EmailDriver` methods take
`provider_message_id`). There is no separate get-by-client-id lookup.

The provider id is a cached lookup, not the message's identity: the `Message-ID` header is.
A provider id can go stale. Microsoft Graph gives a message a new id when it moves to another
folder, including moves made in Outlook, and an IMAP UID belongs to its folder. So drivers
whose ids can change also implement `find_message_by_message_id(mailbox_id, message_id)`.
When a message call on a stored message comes back not-found, the driver manager's wrapper
(`drivers/message_refs.py`) finds the message again by its `Message-ID`, saves the new id on
the stored message, and retries the call once. The stored id stays the first choice because
it is a direct lookup; the `Message-ID` search is the fallback.

`opts` may include: folder/label filter, date range, pagination cursor, unread-only flag.

A `RawMessage` includes:

- Canonical headers: `Message-ID`, `In-Reply-To`, `References`, `From`, `To`, `Cc`, `Bcc`, `Subject`, `Date`.
- Body content in available MIME parts (text/plain, text/html).
- Attachment manifests (filename, content-type, size, content-id for inline).
- Client-specific metadata (provider message ID, thread ID, labels, flags).

### Message Content and Attachments

```
messages.getBody(connection, mailboxId, messageId, format?) → MessageBody
messages.getAttachment(connection, mailboxId, messageId, attachmentId) → AttachmentContent
messages.getHeaders(connection, mailboxId, messageId) → Headers
```

`MessageBody` includes the raw MIME content in requested format (html, text, or both). The rendering layer is responsible for producing simplified HTML, markdown, or image variants from this raw content, but the driver must provide the source material.

### Exclusive Content Extraction (Optional Capability)

```
messages.getExclusiveContent?(connection, mailboxId, messageId) → ExclusiveBody | null
```

Some providers or clients can natively separate the new content in a reply from quoted prior messages. If the driver supports this, it should expose it. If not, the system falls back to its built-in quote-trimming logic.

This is an optional capability. Drivers that do not support it simply do not implement this method.

### Sending and Drafting

```
send.compose(connection, mailboxId, message) → SendResult        # EmailDriver.send_message
send.reply(connection, mailboxId, inReplyTo, message) → SendResult # EmailDriver.send_reply
drafts.create(connection, mailboxId, message) → DraftId           # EmailDriver.create_draft
drafts.createReply(connection, mailboxId, inReplyTo, message) → DraftId   # EmailDriver.create_reply
drafts.createForward(connection, mailboxId, originalMessageId, message) → DraftId  # EmailDriver.create_forward
drafts.update(connection, mailboxId, draftId, message) → void     # EmailDriver.update_draft
drafts.delete(connection, mailboxId, draftId) → void              # EmailDriver.delete_draft
drafts.send(connection, mailboxId, draftId) → SendResult          # EmailDriver.send_draft
```

Forwarding is performed by building a forward draft (`create_forward`) and sending it (`send_draft`),
or by composing directly — there is no single `send.forward` method on the canonical Protocol.
`create_reply`/`create_forward` construct provider-native reply/forward drafts (quoting, headers) so
the agent doesn't reassemble them by hand.

`SendResult` includes the `Message-ID` of the sent message and any provider-specific identifiers.

Outbound messages include: recipients (to, cc, bcc), subject, body (html and/or text), attachments, and reply headers (`In-Reply-To`, `References`).

### Folder and Label Management (Optional Capability)

```
folders.list?(connection, mailboxId) → Folder[]
folders.move?(connection, mailboxId, messageId, targetFolderId) → void
labels.list?(connection, mailboxId) → Label[]
labels.apply?(connection, mailboxId, messageId, labelId) → void
labels.remove?(connection, mailboxId, messageId, labelId) → void
```

Not all providers support folders or labels. Drivers expose these only if the backend supports them.

### Flag and Status Management

```
flags.markRead(connection, mailboxId, messageId) → void
flags.markUnread(connection, mailboxId, messageId) → void
flags.flag(connection, mailboxId, messageId) → void
flags.unflag(connection, mailboxId, messageId) → void
```

### Event Monitoring

```
events.watch(connection, mailboxId, callback) → Subscription
events.unwatch(subscription) → void
events.poll(connection, mailboxId, since?) → EmailEvent[]
```

An `EmailEvent` represents a change in the mailbox:

- `message-received` — a new message arrived.
- `message-sent` — an outbound message was sent (possibly by another client).
- `message-moved` — a message was moved to a different folder.
- `message-deleted` — a message was deleted.
- `flags-changed` — read/unread/flagged status changed.

Drivers must support at least one of:

- **Push** (`events.watch`): register a callback that fires on mailbox changes. Suitable for providers with webhook or push notification support (Graph subscriptions, Gmail push notifications, IMAP IDLE).
- **Poll** (`events.poll`): return changes since a given checkpoint. Suitable for providers without push support or as a fallback.

The orchestrator uses these events to trigger conversation starts or wake-ups.

### Capability Declaration

```
driver.capabilities(connection, mailboxId) → DriverCapabilities
```

Returns a structured object declaring which optional interfaces the driver supports:

```
{
  exclusiveContent: boolean,
  folders: boolean,
  labels: boolean,
  push: boolean,
  search: boolean,
  nativeThreading: boolean,
  batchOperations: boolean,
}
```

The orchestrator and rendering layer use this to decide when to fall back to built-in implementations (e.g., quote trimming if `exclusiveContent` is false).

## Authentication and Credentials

### Credential Types

Drivers must support at minimum one of:

- **OAuth 2.0** — for cloud providers (Microsoft Graph, Gmail API). The driver initiates or consumes OAuth flows and manages token refresh.
- **App Password / IMAP Credentials** — for direct protocol access. Credentials are injected from the secrets store.
- **Service Account / API Key** — for server-to-server access in cloud deployments.

### Credential Injection

- Credentials are never stored in agent conversation state or model context.
- The driver receives credentials from the system's secrets store at connection time.
- Token refresh must be handled transparently by the driver; callers should not need to manage token lifecycles.
- If a credential becomes invalid (revoked, expired beyond refresh), the driver must surface a clear `AuthenticationFailed` error.

### Security Requirements

- Connections must use TLS. Drivers must not allow unencrypted transport for production use.
- OAuth tokens must be stored encrypted at rest.
- Drivers must not log message content or credentials at any log level that might be visible to operators in production.

## Canonical Identity Mapping

The email driver is the entry point for raw messages, but canonical identity computation happens above the driver layer. The driver's responsibility is to provide:

- The raw `Message-ID` header for each message.
- The raw `In-Reply-To` and `References` headers.
- Any client-native thread or conversation identifier (as secondary metadata).

The message normalization layer above the driver computes the canonical `Conversation-ID` from these headers.

## Error Handling

The driver must surface errors using a normalized error type hierarchy:

- `AuthenticationFailed` — credentials are invalid or expired beyond recovery.
- `NotFound` — requested message, mailbox, or attachment does not exist.
- `RateLimited` — the provider has throttled requests. Must include retry-after hint if available.
- `Unavailable` — the provider is unreachable or returning server errors.
- `PermissionDenied` — the authenticated user does not have access to the requested resource.
- `InvalidInput` — the caller provided malformed parameters.

Transient errors (`Unavailable`, `RateLimited`) must be distinguishable from permanent errors so the orchestrator can retry with appropriate backoff.

## Expected Implementations

### IMAP/SMTP

- Standard protocol driver for any RFC-compliant mail server.
- Message retrieval via IMAP FETCH; sending via SMTP.
- Event monitoring via IMAP IDLE (push) or periodic POLL.
- Widest compatibility but fewest native capabilities (no labels, limited search).
- Authentication via username/password or OAuth (XOAUTH2/OAUTHBEARER).

### Microsoft Graph

- REST API driver for Outlook / Microsoft 365 mailboxes.
- OAuth 2.0 with Microsoft identity platform.
- Push via Graph subscriptions (webhooks for new messages).
- Supports folders, categories (as labels), rich search, and native threading.
- Supports exclusive content via the `uniqueBody` property.

### Gmail API

- REST API driver for Google Workspace and consumer Gmail.
- OAuth 2.0 with Google identity.
- Push via Google Cloud Pub/Sub notifications.
- Supports labels, search (Gmail query syntax), and native threading.
- May require thread-expansion logic since Gmail threads are label-based.

### Custom / User-Implemented

- Downstream users may implement the driver interface for unsupported providers.
- The interface is intentionally minimal in required methods and generous in optional capabilities.
- Custom drivers register through the same mechanism as built-in ones; no fork required.

## Interaction with Other Components

### Message Normalization Layer

- Receives `RawMessage` from the driver.
- Computes canonical `Message-ID` and `Conversation-ID`.
- Produces render variants (simplified HTML, markdown, image).
- Applies quote trimming (built-in or via driver's `getExclusiveContent`).

### Persistence Driver

- Normalized messages are stored through the persistence driver.
- The email driver itself does not persist; it is a transport/access layer.

### Orchestrator

- Subscribes to `events.watch` or runs `events.poll` to detect new messages.
- On `message-received`, triggers conversation creation or wake-up.

### Agent Runtime (via Tools)

- Agent tools for email inspection call back into the email driver to fetch headers, bodies, attachments on demand.
- Agent tools for sending call `send.reply`, `drafts.save`, etc.
- All send operations are policy-gated before reaching the driver.

### Setup Agent

- Uses `driver.connect` and `driver.healthCheck` during initial configuration.
- Tests fetch and optionally send capability.
- Reports mailbox enumeration results to the user.

## Event Delivery Guarantees

- The system must tolerate duplicate event delivery. The same `message-received` event arriving twice must not create duplicate messages in persistence (idempotent upsert on `Message-ID`).
- The system must tolerate delayed delivery. A message event arriving after the message was already discovered through polling must not corrupt state.
- Events must include enough metadata to identify the affected message (at minimum: `Message-ID` or client-native ID, mailbox, event type, timestamp).

## Performance Guidance

- Message listing should support pagination with stable cursors.
- Attachment retrieval should support streaming for large files rather than buffering entirely in memory.
- Push subscriptions should be preferred over polling where available to reduce latency between email arrival and agent wake-up.
- Drivers should implement connection pooling or keep-alive for protocol-based backends (IMAP, SMTP).
- Rate-limited responses must propagate retry-after timing to the orchestrator so it can schedule retries without tight loops.

## Testing Contract

Each driver implementation should pass a standard conformance test suite that validates:

- Connection lifecycle (connect, health check, disconnect, reconnect after failure).
- Message retrieval by canonical ID and by client ID.
- Send and verify round-trip (send a message, retrieve it, confirm headers).
- Event delivery (simulate new message, confirm event fires or appears in poll).
- Lock interaction (confirm driver does not interfere with persistence driver locks).
- Error surfacing (simulate auth failure, rate limit, not-found, and verify normalized error types).

The conformance suite should be runnable against a mock server or a live test account.