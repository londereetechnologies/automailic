import { useEffect, useRef } from "react";


// A shared, module-level LIFO nav stack (T07.G3). Each open overlay/thread pushes one
// history entry; a single popstate listener unwinds them **top-first**, so one Back
// closes only the topmost layer (previously every mounted hook closed at once when
// overlays were stacked, e.g. a drawer opened over a thread). Programmatic close pops the
// entry we added so the history stack doesn't drift.
//
// Forward-reopen is intentionally out of scope: layers have no onEnter, so the browser
// Forward button does not re-open a closed layer (see docs/mail-ui-animation.md, G3).

interface Layer {
  seq: number;
  close: () => void;
}

const stack: Layer[] = [];
let seq = 0;
let listening = false;

function currentSeq(): number {
  const state = window.history.state as { acSeq?: unknown } | null;
  return state && typeof state.acSeq === "number" ? state.acSeq : 0;
}

export interface NavState {
  acSeq: number;
  // The open thread key the entry represents (T07.G3). Carried so the thread survives
  // navigation across overlay entries (drawer/search/modal/draft) stacked above it.
  acThread: string | null;
}

// Allocate the next history entry's state, inheriting the current entry's `acThread`
// unless the caller overrides it (the thread sync sets it; overlays inherit it).
export function nextNavState(patch?: { acThread?: string | null }): NavState {
  seq += 1;
  const cur = window.history.state as { acThread?: string | null } | null;
  const acThread = patch && patch.acThread !== undefined ? patch.acThread : cur?.acThread ?? null;
  return { acSeq: seq, acThread };
}

function onPopState(event: PopStateEvent): void {
  const state = event.state as { acSeq?: unknown } | null;
  const target = state && typeof state.acSeq === "number" ? state.acSeq : 0;
  // Navigated back past one or more layers → close them, newest first.
  while (stack.length && stack[stack.length - 1].seq > target) {
    stack.pop()!.close();
  }
}

function ensureListening(): void {
  if (listening || typeof window === "undefined") return;
  window.addEventListener("popstate", onPopState);
  listening = true;
}


export function useHistoryBackClose(open: boolean, onClose: () => void): void {
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!open || typeof window === "undefined") return;
    ensureListening();
    // Overlay entries inherit the current acThread so Back/Forward across them never
    // clobbers the open thread (T07.G3).
    const state = nextNavState();
    const layer: Layer = { seq: state.acSeq, close: () => onCloseRef.current() };
    stack.push(layer);
    window.history.pushState(state, "");

    return () => {
      const idx = stack.indexOf(layer);
      if (idx === -1) {
        // Already removed by a Back navigation — the entry is gone; nothing to undo.
        return;
      }
      stack.splice(idx, 1);
      // Programmatic close (the overlay was dismissed in-app): pop the entry we pushed,
      // but only if it's still the current one (LIFO) so we don't rewind unrelated state.
      if (currentSeq() === layer.seq) window.history.back();
    };
  }, [open]);
}
