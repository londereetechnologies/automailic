import { useCallback, useReducer, useRef } from "react";

// A snapshot of the editable draft state that undo/redo restores. Only the fields an
// edit (the user or the AI strip) can mutate are tracked — recipients/attachments are
// out of scope, so an AI rewrite and a hand edit undo to the same place.
export interface DraftSnapshot {
  subject: string;
  bodyHtml: string;
}

// Rapid edits (a typing burst) collapse into a single history entry once the user
// pauses for this long, so one Cmd+Z doesn't walk back character by character.
const COALESCE_MS = 500;

// A linear undo/redo history for the draft editor. The contenteditable body is
// uncontrolled and an AI edit replaces its `innerHTML` outright — which wipes the
// browser's native undo stack — so we keep our own. The hook is DOM-agnostic: the
// editor supplies `capture` (read current state) and applies whatever snapshot
// undo()/redo() hand back.
export function useDraftHistory(capture: () => DraftSnapshot) {
  const stackRef = useRef<DraftSnapshot[]>([]);
  // Pointer into `stack` for the currently-shown state. -1 until reset() seeds a base.
  const indexRef = useRef(-1);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Bumps a counter purely to re-render so canUndo/canRedo (read from refs) refresh.
  const [, bump] = useReducer((n: number) => n + 1, 0);

  const same = (a: DraftSnapshot, b: DraftSnapshot) =>
    a.subject === b.subject && a.bodyHtml === b.bodyHtml;

  const clearTimer = () => {
    if (timerRef.current) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  };

  const pushNow = useCallback((snap: DraftSnapshot) => {
    const stack = stackRef.current;
    // A new entry invalidates any redo tail past the current position.
    if (indexRef.current < stack.length - 1) stack.length = indexRef.current + 1;
    const top = stack[indexRef.current];
    if (top && same(top, snap)) return; // no-op edits don't create entries
    stack.push(snap);
    indexRef.current = stack.length - 1;
    bump();
  }, []);

  // Seed the base entry from the initial draft content, discarding any prior history.
  const reset = useCallback((snap: DraftSnapshot) => {
    clearTimer();
    stackRef.current = [snap];
    indexRef.current = 0;
    bump();
  }, []);

  // Record the current editor state. `coalesce` (typing) defers the entry until the
  // user pauses, folding a burst into one step; otherwise it lands immediately.
  const record = useCallback(
    (coalesce = false) => {
      clearTimer();
      if (coalesce) {
        timerRef.current = setTimeout(() => {
          timerRef.current = null;
          pushNow(capture());
        }, COALESCE_MS);
      } else {
        pushNow(capture());
      }
    },
    [capture, pushNow],
  );

  // Push an explicit snapshot (e.g. the result of an AI edit, where React state hasn't
  // committed yet so capture() would read a stale value).
  const commit = useCallback(
    (snap: DraftSnapshot) => {
      clearTimer();
      pushNow(snap);
    },
    [pushNow],
  );

  // Land any pending coalesced entry now — call before a discrete op (AI edit, format
  // command) so the pre-op state is a real boundary the user can return to.
  const flush = useCallback(() => {
    if (!timerRef.current) return;
    clearTimer();
    pushNow(capture());
  }, [capture, pushNow]);

  const undo = useCallback((): DraftSnapshot | null => {
    flush(); // don't lose an in-progress typing burst
    if (indexRef.current <= 0) return null;
    indexRef.current -= 1;
    bump();
    return stackRef.current[indexRef.current];
  }, [flush]);

  const redo = useCallback((): DraftSnapshot | null => {
    if (indexRef.current >= stackRef.current.length - 1) return null;
    indexRef.current += 1;
    bump();
    return stackRef.current[indexRef.current];
  }, []);

  return {
    reset,
    record,
    commit,
    flush,
    undo,
    redo,
    canUndo: indexRef.current > 0,
    canRedo: indexRef.current < stackRef.current.length - 1,
  };
}
