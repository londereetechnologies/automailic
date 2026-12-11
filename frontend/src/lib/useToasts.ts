import { useCallback, useRef, useState } from "react";

// useToasts — minimal transient-notice store (Vitals). For actions that return to their
// prior state on failure (a control that didn't take), a toast is the right surface:
// brief, non-blocking, auto-dismissing. Errors that belong inline (a failed chat send)
// use a bubble instead. A toast may carry one action (e.g. Undo); taking it dismisses
// the toast.
export interface ToastAction {
  label: string;
  onClick: () => void;
}

export interface Toast {
  id: number;
  message: string;
  tone: "error" | "info";
  action?: ToastAction;
}

export interface ToastOptions {
  action?: ToastAction;
  // How long it stays; defaults to the hook's timeout. An action wants a little longer.
  timeoutMs?: number;
}

export function useToasts(timeoutMs = 4000) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const idRef = useRef(0);

  const dismiss = useCallback((id: number) => {
    setToasts((list) => list.filter((t) => t.id !== id));
  }, []);

  const push = useCallback(
    (message: string, tone: Toast["tone"] = "error", options: ToastOptions = {}) => {
      const id = (idRef.current += 1);
      setToasts((list) => [...list, { id, message, tone, action: options.action }]);
      setTimeout(() => dismiss(id), options.timeoutMs ?? timeoutMs);
      return id;
    },
    [dismiss, timeoutMs],
  );

  return { toasts, push, dismiss };
}
