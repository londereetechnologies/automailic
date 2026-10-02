import { useEffect, useState } from "react";

import { apiRequest } from "@/lib/api";

// Who is looking at the screen — to tell whether a per-user sign-in card is theirs to finish.
// With a session it is the session's user (GET /api/auth/me); on the trusted local host (no
// session) it is the workspace owner, which is who a per-user sign-in there belongs to (GET
// /api/me). Asked once per page load and tenant; null when it can't be told.

const viewers = new Map<string, Promise<string | null>>();

async function lookUp(tenantId?: string): Promise<string | null> {
  try {
    const me = await apiRequest<{ user_id?: unknown }>("/api/auth/me", { tenant: false });
    if (typeof me.user_id === "string" && me.user_id) return me.user_id;
  } catch {
    /* no session: the trusted local host */
  }
  try {
    const me = await apiRequest<{ user_id?: unknown }>("/api/me", { tenantId });
    return typeof me.user_id === "string" && me.user_id ? me.user_id : null;
  } catch {
    return null;
  }
}

/** The viewer's user id; `undefined` while it is being looked up, `null` when unknown. */
export function useViewerId(tenantId?: string): string | null | undefined {
  const key = tenantId ?? "";
  const [viewer, setViewer] = useState<{ key: string; id: string | null } | null>(null);
  useEffect(() => {
    let current = true;
    let pending = viewers.get(key);
    if (!pending) {
      pending = lookUp(tenantId);
      viewers.set(key, pending);
    }
    void pending.then((id) => {
      if (current) setViewer({ key, id });
    });
    return () => {
      current = false;
    };
  }, [key, tenantId]);
  return viewer && viewer.key === key ? viewer.id : undefined;
}

/**
 * Why the viewer can't press Sign in on a card, or null when they can. A per-user card is its
 * person's own sign-in (their account, their conversation): nobody else can finish it, and the
 * start call would be refused. While the viewer is unknown (still looking, or it couldn't be
 * told) the button stays live — the server has the final word.
 */
export function ownSignInLock(
  card: { connection?: string; userId?: string },
  viewerId: string | null | undefined,
): string | null {
  if (card.connection !== "per_user" || !card.userId || !viewerId || viewerId === card.userId) return null;
  return "Only the person this chat belongs to can connect their own account.";
}
