import { useRef } from "react";
import type { ReactNode } from "react";
import { ForwardIcon, PencilIcon, SparkleIcon } from "@/components/icons";

import { useViewTransition } from "@/lib/useViewTransition";


export type DraftKind = "reply" | "reply-all" | "forward" | "agent";
export type DraftStatus = "draft" | "autosaved" | "ai";

const KIND_LABEL: Record<DraftKind, string> = {
  reply: "Reply draft",
  "reply-all": "Reply-all draft",
  forward: "Forward draft",
  agent: "Agent draft",
};

const KIND_ICON: Record<DraftKind, ReactNode> = {
  reply: <PencilIcon width={13} height={13} />,
  "reply-all": <PencilIcon width={13} height={13} />,
  forward: <ForwardIcon width={13} height={13} />,
  agent: <SparkleIcon width={13} height={13} />,
};


// A compact, tappable indicator that a draft exists — shown in the conversation in place
// of an inline editor (which would balloon the thread and nest a scroller). Tapping opens
// the DraftSurface: a bottom popout on desktop, a full-screen view on mobile. Reply chips
// anchor in-flow under the message they answer; forward / agent chips pin above the
// composer (the parent decides placement). See docs/mail-ui.md + [[drafts-design]] (T07.F3).
export function DraftChip({
  kind,
  recipients,
  snippet,
  status,
  onOpen,
  morph,
}: {
  kind: DraftKind;
  recipients?: string;
  snippet?: string;
  status?: DraftStatus;
  onOpen: () => void;
  // When true, this chip carries the shared morph name so a closing DraftSurface morphs
  // back into it (T07.G4, reverse of the open morph).
  morph?: boolean;
}) {
  const detail = [recipients, snippet ? `“${snippet}”` : null].filter(Boolean).join(" · ");
  const { navigate } = useViewTransition();
  const ref = useRef<HTMLButtonElement>(null);

  // G4: morph this chip into the full-screen DraftSurface. Tag the chip with the shared
  // name (so it's the OLD snapshot of the morph), then flip `editing` inside a View
  // Transition; the surface's root carries the same name as the NEW snapshot. Cleared
  // shortly after (the chip unmounts on open). Degrades to an instant open elsewhere.
  function handleOpen() {
    const el = ref.current;
    if (el) {
      el.style.viewTransitionName = "ac-draft-card";
      window.setTimeout(() => {
        if (el) el.style.viewTransitionName = "";
      }, 500);
    }
    navigate(onOpen, { direction: "forward" });
  }

  return (
    <button
      ref={ref}
      type="button"
      onClick={handleOpen}
      className="flex min-h-11 w-full items-center gap-2 rounded-lg border border-dashed px-3 py-2 text-left text-xs transition hover:brightness-[0.98] md:min-h-0"
      style={{
        borderColor: "var(--ac-accent)",
        background: "var(--ac-accent-soft)",
        viewTransitionName: morph ? "ac-draft-card" : undefined,
      }}
    >
      <span className="shrink-0" style={{ color: "var(--ac-accent)" }} aria-hidden="true">
        {KIND_ICON[kind]}
      </span>
      <span className="min-w-0 flex-1 truncate text-stone-700">
        <span className="font-semibold text-stone-800">{KIND_LABEL[kind]}</span>
        {detail ? <span className="text-stone-500"> {"·"} {detail}</span> : null}
      </span>
      {status === "ai" ? (
        <span className="shrink-0 rounded-full bg-amber-100 px-2 py-0.5 text-[10px] font-medium text-amber-700">
          Edited by AI
        </span>
      ) : status === "autosaved" ? (
        <span className="shrink-0 text-[10px] text-stone-400">autosaved</span>
      ) : null}
      <span className="shrink-0 text-stone-400" aria-hidden="true">
        {"›"}
      </span>
    </button>
  );
}
