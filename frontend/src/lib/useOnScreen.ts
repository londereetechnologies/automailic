import { useEffect, useRef, useState, type RefObject } from "react";


export interface OnScreenOptions {
  // Constrain visibility to a scroll container (the conversation scroller for
  // read-tracking) rather than the browser viewport.
  root?: Element | null;
  rootMargin?: string;
  // Fraction of the element that must be visible to count as on-screen (≈0.6 for
  // mark-as-read so a sliver scrolling past doesn't count).
  threshold?: number;
  // Stop observing after the first time the element is on-screen. Read-tracking is
  // one-way (unread → read), so a message is marked once and never re-evaluated.
  once?: boolean;
}


// Observe an element and report whether it is sufficiently on-screen. Backs T07.F6
// (mark-as-read by viewport visibility) and the dwell/visibility checks the mobile
// view-model relies on; see docs/mail-ui.md.
export function useOnScreen<T extends Element>(
  options: OnScreenOptions = {},
): [RefObject<T>, boolean] {
  const { root = null, rootMargin, threshold = 0, once = false } = options;
  const ref = useRef<T>(null);
  const [onScreen, setOnScreen] = useState(false);

  useEffect(() => {
    const el = ref.current;
    if (!el || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) {
          setOnScreen(true);
          if (once) observer.disconnect();
        } else if (!once) {
          setOnScreen(false);
        }
      },
      { root, rootMargin, threshold },
    );
    observer.observe(el);
    return () => observer.disconnect();
  }, [root, rootMargin, threshold, once]);

  return [ref, onScreen];
}
