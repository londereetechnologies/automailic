import type { ConversationSummary } from "@/lib/types";

// Mail is blue, the agent is brick. The status dot speaks in those two colors so a
// glance down the list reads as "what needs me, and from which side".
const MAIL_BLUE = "#2563eb";
const AGENT_BRICK = "#c0432b";
const FAIL_RED = "#dc2626";

// The five states the dot can communicate (see deriveThreadStatus for the cascade):
//  - working      : the agent is mid-run            → pulsing brick disc
//  - hitl         : the agent is awaiting approval  → brick triangle (points up)
//  - failed       : the agent's last run errored    → red ✕
//  - unread-mail  : new inbound mail, agent idle    → solid blue disc
//  - unread-agent : unseen agent reply, agent idle  → solid brick disc
//  - read         : nothing unread                  → hollow ring, colored by who
//                                                      took the last turn
export type DotStatus =
  | { kind: "working" }
  | { kind: "hitl" }
  | { kind: "failed" }
  | { kind: "unread-mail" }
  | { kind: "unread-agent" }
  | { kind: "read"; lastTurn: "mail" | "agent" | "user" | null };

const LABELS: Record<DotStatus["kind"], string> = {
  working: "Agent is working",
  hitl: "Awaiting your approval",
  failed: "The agent's last run failed",
  "unread-mail": "Unread mail",
  "unread-agent": "Unread agent message",
  read: "Read",
};

// Map the available thread/conversation signals to a single dot state. Precedence
// (most urgent first): working → awaiting-approval → unread mail → unread agent →
// read. `mailUnread` comes from the provider flags on the thread; the rest come
// from the conversation summary (event-stream derived).
export function deriveThreadStatus(
  mailUnread: boolean,
  conversation?: ConversationSummary | null,
): DotStatus {
  const agentStatus = conversation?.agent_status ?? "idle";
  if (agentStatus === "thinking" || agentStatus === "running") {
    return { kind: "working" };
  }
  if ((conversation?.pending_approvals ?? 0) > 0 || agentStatus === "waiting_approval") {
    return { kind: "hitl" };
  }
  if (agentStatus === "failed" || agentStatus === "error") {
    return { kind: "failed" };
  }
  if (mailUnread || (conversation?.unread_count ?? 0) > 0) {
    return { kind: "unread-mail" };
  }
  if ((conversation?.agent_unread_count ?? 0) > 0) {
    return { kind: "unread-agent" };
  }
  const actor = conversation?.last_turn_actor;
  const lastTurn =
    actor === "mail" || actor === "agent" || actor === "user" ? actor : null;
  return { kind: "read", lastTurn };
}

// A tiny, presentational status indicator sized to sit left of a sender avatar. All
// five states fit in the same ~10px box so rows don't shift as state changes.
export function StatusDot({ status, className = "" }: { status: DotStatus; className?: string }) {
  const title = LABELS[status.kind];
  const box = `relative inline-flex h-2.5 w-2.5 items-center justify-center ${className}`;

  if (status.kind === "working") {
    return (
      <span className={box} title={title} aria-label={title}>
        <span
          className="ac-dot-pulse block h-2.5 w-2.5 rounded-full"
          style={{ backgroundColor: AGENT_BRICK }}
        />
      </span>
    );
  }

  if (status.kind === "hitl") {
    // An up-pointing triangle: a downward chevron would read as "expandable", so it
    // points up to stay unambiguous (a flag, not a disclosure control).
    return (
      <span className={box} title={title} aria-label={title}>
        <span
          className="block h-0 w-0"
          style={{
            borderLeft: "5px solid transparent",
            borderRight: "5px solid transparent",
            borderBottom: `8px solid ${AGENT_BRICK}`,
          }}
        />
      </span>
    );
  }

  if (status.kind === "failed") {
    // Static red ✕ — the agent's last run errored and needs attention.
    return (
      <span className={box} title={title} aria-label={title}>
        <svg width="9" height="9" viewBox="0 0 10 10" style={{ color: FAIL_RED }}>
          <path d="M2 2l6 6M8 2l-6 6" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" />
        </svg>
      </span>
    );
  }

  if (status.kind === "unread-mail" || status.kind === "unread-agent") {
    const color = status.kind === "unread-mail" ? MAIL_BLUE : AGENT_BRICK;
    return (
      <span className={box} title={title} aria-label={title}>
        <span className="block h-2.5 w-2.5 rounded-full" style={{ backgroundColor: color }} />
      </span>
    );
  }

  // read — hollow ring, colored by who took the last turn (agent → brick, else blue).
  const ringColor = status.lastTurn === "agent" ? AGENT_BRICK : MAIL_BLUE;
  return (
    <span className={box} title={title} aria-label={title}>
      <span
        className="block h-2.5 w-2.5 rounded-full border-[1.5px] bg-transparent"
        style={{ borderColor: ringColor, opacity: 0.55 }}
      />
    </span>
  );
}

// Deterministic per-sender avatar disc (initial + hashed palette color). Shares the
// hashing in lib/format so the same address is always the same color everywhere.
export function SenderAvatar({
  initial,
  bg,
  fg,
  className = "",
}: {
  initial: string;
  bg: string;
  fg: string;
  className?: string;
}) {
  return (
    <span
      className={`inline-flex h-8 w-8 shrink-0 select-none items-center justify-center rounded-full text-xs font-semibold ${className}`}
      style={{ backgroundColor: bg, color: fg }}
      aria-hidden="true"
    >
      {initial}
    </span>
  );
}
