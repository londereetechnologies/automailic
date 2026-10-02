import { cn } from "@/lib/cn";

// Skeleton — shimmer placeholders for API/data loads (see Vitals design language).
// Replaces the static "Loading…" text idiom. Skeleton geometry mirrors the real
// content so the list/card doesn't reflow when data lands. `ac-skeleton` carries the
// shimmer (and is disabled under prefers-reduced-motion).

// A single shimmering bar — the building block for everything else.
export function Skeleton({ className = "" }: { className?: string }) {
  return <span className={cn("ac-skeleton block", className)} aria-hidden="true" />;
}

// One placeholder row shaped like a ThreadPreviewRow: status dot · avatar · two lines.
function SkeletonRow() {
  return (
    <div className="flex items-center gap-3 px-5 py-3">
      <Skeleton className="h-2.5 w-2.5 shrink-0 rounded-full" />
      <Skeleton className="h-8 w-8 shrink-0 rounded-full" />
      <div className="min-w-0 flex-1">
        <div className="flex items-center justify-between gap-2">
          <Skeleton className="h-3 w-40 max-w-[60%]" />
          <Skeleton className="h-2.5 w-10 shrink-0" />
        </div>
        <Skeleton className="mt-2 h-2.5 w-[80%]" />
      </div>
    </div>
  );
}

// A card-shaped placeholder (e.g. an email body loading).
function SkeletonCard() {
  return (
    <div className="space-y-2 px-1 py-1">
      <Skeleton className="h-3 w-1/2" />
      <Skeleton className="h-2.5 w-full" />
      <Skeleton className="h-2.5 w-full" />
      <Skeleton className="h-2.5 w-2/3" />
    </div>
  );
}

// `loading` block for a surface. `slow` swaps in the "taking longer than usual" caption
// (the only text that appears over a skeleton), driven by the API soft-stall threshold.
export function SkeletonList({
  rows = 4,
  variant = "list",
  slow = false,
  className = "",
}: {
  rows?: number;
  variant?: "list" | "card" | "line";
  slow?: boolean;
  className?: string;
}) {
  return (
    <div className={className} role="status" aria-label={slow ? "Taking longer than usual" : "Loading"}>
      {variant === "card" ? (
        <SkeletonCard />
      ) : variant === "line" ? (
        <div className="space-y-2 px-5 py-3">
          {Array.from({ length: rows }).map((_, i) => (
            <Skeleton key={i} className="h-2.5 w-full" />
          ))}
        </div>
      ) : (
        Array.from({ length: rows }).map((_, i) => <SkeletonRow key={i} />)
      )}
      {slow ? (
        <p className="px-5 py-2 text-[11px] text-stone-400">Taking longer than usual…</p>
      ) : null}
    </div>
  );
}
