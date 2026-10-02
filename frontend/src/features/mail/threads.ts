import type { MailMessageSummary } from "@/lib/types";

// A thread is a group of folder messages sharing a provider thread key. `latest`
// is the newest message (drives the preview); `messages` is sorted oldest→newest.
export interface MailThread {
  key: string;
  messages: MailMessageSummary[];
  latest: MailMessageSummary;
  unread: boolean;
}

function messageTime(m: MailMessageSummary): number {
  const raw = m.received_at || m.date || m.created_at;
  const parsed = raw ? Date.parse(raw) : NaN;
  return Number.isNaN(parsed) ? 0 : parsed;
}

/** Group a folder's messages (newest-first from the API) into threads. */
export function groupThreads(messages: MailMessageSummary[]): MailThread[] {
  const groups = new Map<string, MailMessageSummary[]>();
  const order: string[] = [];
  for (const m of messages) {
    const key = m.thread_id || m.provider_message_id;
    const list = groups.get(key);
    if (list) list.push(m);
    else {
      groups.set(key, [m]);
      order.push(key);
    }
  }
  return order.map((key) => {
    const list = [...groups.get(key)!].sort((a, b) => messageTime(a) - messageTime(b));
    const latest = list[list.length - 1];
    const unread = list.some((m) => m.flags?.read === false);
    return { key, messages: list, latest, unread };
  });
}
