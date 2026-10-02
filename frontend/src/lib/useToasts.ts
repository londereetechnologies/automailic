import { useCallback, useRef, useState } from "react";

// useToasts — minimal transient-notice store (Vitals). For actions that return to their
// prior state on failure (a control that didn't take), a toast is the right surface:
// brief, non-blocking, auto-dismissing. Errors that belong inline (a failed chat send)
// use a bubble instead.
export interface Toast {
  id: number;
  message: string;
  tone: "error" | "info";
}

export function useToasts(timeoutMs = 4000) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const idRef = useRef(0);

  const dismiss = useCallback((id: number) => {
    setToasts((list) => list.filter((t) => t.id !== id));
  }, []);

  const push = useCallback(
    (message: string, tone: Toast["tone"] = "error") => {
      const id = (idRef.current += 1);
      setToasts((list) => [...list, { id, message, tone }]);
      setTimeout(() => dismiss(id), timeoutMs);
    },
    [dismiss, timeoutMs],
  );

  return { toasts, push, dismiss };
}
