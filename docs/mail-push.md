# Mail sync and push

**Status:** "Sync now" and the configuration are built (Sep 2026). Microsoft Graph push exists
in code but is **not enabled** anywhere: it needs a public HTTPS endpoint, which the owner
decides how to host. Read "Before turning push on" first.

Code: `src/automailic/ingest/supervisor.py` (`sync_now`, `sync_summary`, the poll loop),
`src/automailic/api/routes/mail.py` (`POST /api/mail/{mailbox_id}/sync`, the Graph receiver
`POST /api/mail/webhooks/graph`, `last_synced_at` on `GET /api/mail/mailboxes`),
`src/automailic/cli.py` (config keys, env overrides, `serve` flags),
`frontend/src/features/mail/useMailSync.ts` and `MailSyncButton.tsx`. Tests:
`tests/test_mail_sync.py`, `tests/test_mail_watch_supervisor.py`.

## How new mail arrives

The mail watch (`MailWatchSupervisor`) runs one loop per connected mailbox. Each round asks the
provider what changed since the last saved cursor and ingests the new messages (rules,
classifiers and agent wakes follow; agent turns run in the background, so a round never waits
on one).

- **Polling** is the default: every 30 s (`mail_watch_poll_seconds`, minimum 10). A driver may
  ask for a tighter cadence: the local sandbox mailbox polls about every second.
- **Push** (Microsoft Graph only, "webhook" drivers): with a public notification URL configured,
  the watch subscribes to Graph change notifications for the Inbox and ingests each one as it
  arrives.
- **The safety poll keeps running** under push. While a subscription is live, the loop slows to
  every 5 minutes (`webhook_safety_interval`): push can drop notifications (Graph throttles slow
  endpoints and gives up after 4 hours), and the delta cursor catches anything missed. With no
  notification URL, or a subscription Graph refused, the loop polls at the normal cadence. (Until
  Sep 2026 a Graph mailbox without push was polled only every 5 minutes.)

### While the server is off

The cursor is saved after every good round, so mail that arrives while the server is down
(stopped, crashed, or the laptop shut) is picked up by the first round after it starts again,
and goes through the program and the agent like any new mail. Agent turns that a shutdown cut
off before they started are run again at start-up (`reconcile_pending_wakes`).

A program's arrival work (copy, mark, move, `later:`) runs after the agent's turn on the
message, by which time the watch has moved past it. So it is recorded before the message is
stored (tenant config `arrival_pending:<conversation>:<Message-ID>`: ids, folder names and the
program's effects, no mail content) and cleared once done. At start-up,
`resume_pending_arrivals` does what is left: after the re-run turn for a conversation that
reconciliation woke, at once for the rest. A record whose message was never stored is dropped,
since that message arrives again.

Providers keep their change history for a limited time: Gmail's `historyId` about a week, a
Graph delta token some days. After a longer outage the provider refuses the saved cursor
(Gmail 404, Graph 410 `syncStateNotFound`); the driver raises `CursorExpiredError`. The watch
then starts a fresh feed and ingests, as live mail, every inbox message received since its last
good poll (less an hour for clock skew), up to the newest 500; ingest de-duplicates the
overlap. The watch state's `extra.cursor_reset` records when and how many. (Until Dec 2026 the
watch retried the refused cursor forever and stopped bringing in mail.) IMAP's UID cursor does
not expire; if the server renumbers the inbox (UIDVALIDITY), the last 3 days are re-scanned.

## Sync now

A quiet refresh button beside the folder title in the inbox header checks for new mail at once.
While it runs, the glyph spins in the data-work cyan; afterwards the header says "Synced just now"
or "Synced 2 min ago", or plainly why it can't ("Sign in to Microsoft to sync", "Couldn't sync",
"Couldn't reach the server"). A successful click refreshes the open folder, which is how new mail
appears. The UI also syncs when the window regains focus if the mailbox last synced over a minute
ago, and re-reads the "last synced" time every minute (a database read, no provider call).

`POST /api/mail/{mailbox_id}/sync` needs visibility of the mailbox (`require_mailbox_visible`:
another user's mailbox is 403, an unknown one 404, the system mailbox 404). It returns:

```json
{"mailbox_id": "primary", "status": "ok", "new_messages": 1,
 "synced_at": "2026-09-27T17:20:04+00:00", "error": null, "coalesced": false}
```

| `status` | Meaning |
| --- | --- |
| `ok` | The round finished; `new_messages` were not stored before. |
| `pending` | Still running after 15 s (e.g. a first-time backfill); the mail arrives when it ends. |
| `needs_sign_in` | The watch stopped on a sign-in error. A new sign-in restarts it. |
| `error` | The poll failed (`error` is scrubbed of URLs and tokens). |
| `unsupported` | The provider has no change feed. |

How it behaves:

- It pokes the mailbox's own loop: a per-mailbox wake event cuts the loop's wait (or its error
  backoff) short. It never starts a second, concurrent poll; polls of one mailbox (loop, webhook
  drain, inline sync) are serialized by a per-mailbox lock.
- Syncs that arrive together share one round. A sync that arrives mid-round waits for the next,
  fresh round, because a poll already in flight may predate the new mail.
- Rate limit: a sync within 5 s of the last sync-triggered round gets that round's answer
  (`coalesced: true`) instead of another provider call.
- It returns once the fetch and ingest finish, not after agent turns.
- A mailbox with no running loop (connected after start-up, or its start failed) gets one
  started. If the mail watch is off in this process (`AUTOMAILIC_MAIL_WATCH=0`, tests), the sync
  polls once inline.

`GET /api/mail/mailboxes` rows carry `last_synced_at` (the watch's last successful poll) and
`sync_status` (`ok`, `error`, `needs_sign_in`, or null before the first sync).

## Configuration

| Setting | config.json key | Env override | `automailic serve` flag |
| --- | --- | --- | --- |
| Push notification URL | `mail_watch_notification_url` | `AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL` | `--mail-watch-notification-url` |
| Poll interval (s, min 10) | `mail_watch_poll_seconds` | `AUTOMAILIC_MAIL_WATCH_POLL_SECONDS` | `--mail-watch-poll-seconds` |

A flag beats the env override, which beats config.json. The flags last for one run; config.json
(next to `host`/`port`) persists. The URL must be absolute `https://`; a bare origin
(`https://mail-hooks.example.com`) gets `/api/mail/webhooks/graph` appended, and an empty flag
turns push off for that run. A bad value stops the server at start-up with a clear message; it
is never silently ignored. When push is configured, `serve` prints
`Mail push: Microsoft Graph notifications go to …`.

## Microsoft Graph push: what it requires

From the Graph docs ("Receive change notifications through webhooks", "subscription resource"):

- **A public HTTPS endpoint.** Graph never delivers to a private or plain-HTTP URL. The
  receiver is `POST /api/mail/webhooks/graph`, exempt from the session gate (it can't carry our
  cookie) and authenticated by `clientState` instead.
- **Validation within 10 s.** When a subscription is created, Graph POSTs
  `?validationToken=…`; the endpoint must answer `200`, `text/plain`, with the URL-decoded token,
  or the subscription isn't created. The route does this before anything else.
- **Acknowledge notifications within 3 s.** A 2xx within 3 s counts as delivered; otherwise
  Graph retries for up to 4 hours. If over 10% of responses in 10 minutes take longer than 3 s,
  new notifications are delayed 10 minutes ("slow"); if over 15% exceed 10 s, they are dropped
  for 10-minute windows ("drop").
- **`clientState`.** A per-subscription secret (`secrets.token_urlsafe(24)`, 32 characters,
  under Graph's 128 limit) that Graph echoes in every notification. The receiver rejects a
  mismatch with 403.
- **Renewal before expiry.** Outlook message subscriptions currently allow up to 10,080 minutes
  (under 7 days; older docs said 4,230). The driver requests 4,200 minutes (about 2.9 days).
  Graph deletes an expired subscription and returns `409 Conflict` for a duplicate (same
  resource and change type) while the old one lives.
- **Optional:** lifecycle notifications (`lifecycleNotificationUrl`: `reauthorizationRequired`,
  `subscriptionRemoved`, `missed`) and a firewall that admits only Microsoft Graph's IP ranges
  ("Additional endpoints for Microsoft 365").

### Renewal: what the supervisor does today

- A live subscription is renewed (`PATCH /subscriptions/{id}`) during a poll round once it is
  within 10 minutes of expiry. With push live, rounds run every 5 minutes, so a running server
  renews before expiry.
- At start-up a missing, expired or nearly expired subscription is created. If Graph refuses
  (URL unreachable, validation failed), the loop logs it and keeps polling at the normal cadence;
  it no longer leaves the mailbox unwatched.
- The poll drops to the safety cadence only while the stored subscription hasn't expired, so if
  push dies the poll speeds back up by itself once the stored expiry passes.

### Before turning push on (known gaps)

1. **`clientState` lives only in the Graph driver's memory.** It is recorded when the
   subscription is created or renewed. After a server restart with a still-valid subscription,
   or any driver reconnect, every notification is rejected (403) until the next renewal, up to
   about 70 hours later. The safety poll still brings the mail in, but push is effectively off.
   Fix: verify against the handle persisted in the watch state (`WatchState.subscription`), or
   re-seed the driver from it before `parse_webhook`.
2. **A failed renewal is never recovered.** If Graph removed the subscription (404 on PATCH), the
   supervisor logs the failure every round and never creates a new one until a restart. Fix: on a
   404/410 renewal, drop the handle and re-create it with a backoff; ideally also subscribe to
   lifecycle notifications.
3. **The receiver ingests inline before answering.** A message fetch plus ingest can exceed
   Graph's 3 s budget and push the endpoint into "slow". Fix: validate `clientState`, answer 202
   at once, and poke the watch (the same wake event "Sync now" uses) so the loop does the delta
   poll.
4. **Creation is retried only at start-up** (or a watch restart after sign-in). With 2 fixed this
   matters less; the poll covers the gap either way.

## Enabling push

Nothing here is enabled on any instance. Pick one route, fix the gaps above, then set the URL and
restart.

### Option A: a tunnel that exposes only the webhook

The owner's server listens on `127.0.0.1`, and a loopback server trusts the host: no session is
required on `/api/*`. **Never tunnel the whole server.** Everything arriving through a local
tunnel comes from `127.0.0.1` and would reach the whole API without sign-in. Expose exactly one
path.

With Cloudflare Tunnel (`cloudflared` on the same machine; ngrok or Tailscale Funnel work the
same way if they can route by path), `~/.cloudflared/config.yml`:

```yaml
tunnel: <TUNNEL-UUID>
credentials-file: /Users/<you>/.cloudflared/<TUNNEL-UUID>.json
ingress:
  # Only the Microsoft Graph receiver is public; its query string (?validationToken=) passes through.
  - hostname: mail-hooks.example.com
    path: ^/api/mail/webhooks/graph$
    service: https://127.0.0.1:3000
    originRequest:
      # automailic serves a certificate from its own local CA; trust that CA for the origin.
      caPool: /Users/<you>/Library/Application Support/automailic/local-ca/automailic-local-ca.pem
      originServerName: localhost
  # Everything else stays private.
  - service: http_status:404
```

Then:

1. `cloudflared tunnel route dns <TUNNEL-UUID> mail-hooks.example.com`, and run the tunnel as a
   service (`cloudflared service install`) so it outlives the terminal.
2. Check that `https://mail-hooks.example.com/api/mail/webhooks/graph?validationToken=ping`
   (POST) returns `ping` and that any other path returns 404.
3. Set `"mail_watch_notification_url": "https://mail-hooks.example.com/api/mail/webhooks/graph"`
   in `~/.automailic/config.json` (or the env var, or `serve --mail-watch-notification-url`) and
   restart the server. It prints the push line; the mailbox's watch state (config key
   `mail_watch_state`) gains a `subscription`.
4. Optional hardening: a Cloudflare WAF rule allowing only Microsoft Graph's published IP ranges
   to that hostname.

`forwarded_allow_ips` stays at its default (`127.0.0.1`): `cloudflared` connects from localhost.

### Option B: Azure Event Hubs, no inbound exposure (not implemented)

Graph can deliver notifications to an Event Hub instead of a URL. The app then reads them over
an outbound connection, so nothing needs to be reachable from the internet, and there is no
validation handshake to answer. What it would take:

- **Azure:** an Event Hubs namespace and hub. Give the "Microsoft Graph Change Tracking" service
  principal (appId `0bf30f3b-4a52-48df-9a82-234910c4a086`) the *Azure Event Hubs Data Sender*
  role on it; RBAC is recommended over the Key Vault + SAS variant, which is deprecated. Give
  automailic' app registration *Azure Event Hubs Data Receiver*. Add a checkpoint store (a blob
  container) or keep checkpoints locally.
- **Subscription:** the same `POST /subscriptions`, with `notificationUrl` set to
  `EventHub:https://<namespace>.servicebus.windows.net/eventhubname/<hub>?tenantId=<primary-domain>`.
  `normalize_notification_url` would need to accept that scheme. `clientState` and renewal work
  as today.
- **App:** a consumer task beside the supervisor (the `azure-eventhub` SDK over AMQP on 5671, or
  WebSockets on 443) that skips Graph's validation messages (`subscriptionId: "NA"`), checks
  `clientState`, resolves the mailbox from `subscriptionId` (`find_mailbox_by_subscription`),
  and pokes that mailbox's watch, the same wake "Sync now" uses. Config keys would cover the
  namespace, hub, consumer group and credential.
- **Cost/limits:** Event Hubs is billed per throughput unit (Basic tier is enough); messages are
  capped at 1 MB, which is fine without rich (resource-data) notifications.

## What the owner needs to decide

- **Hosting:** a tunnel on the Mac (Option A, a domain on Cloudflare), a public server with a
  real certificate, or Event Hubs (Option B, needs building).
- **Before relying on push:** fix gap 1 (clientState after restart) at least, and ideally 2 and
  3.
- Until then, polling at 30 s (or `mail_watch_poll_seconds`) plus "Sync now" is the supported
  path.
