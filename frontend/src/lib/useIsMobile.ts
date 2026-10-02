import { useEffect, useState } from "react";


// Tracks whether the viewport is below Tailwind's `md` breakpoint (768px) — the line
// where the UI folds from two panes into the single-pane mobile stack. Used to switch
// drafting between the inline editor (desktop) and the full-screen DraftSurface (mobile).
const MOBILE_QUERY = "(max-width: 767px)";

export function useIsMobile(): boolean {
  const [isMobile, setIsMobile] = useState(
    () => typeof matchMedia !== "undefined" && matchMedia(MOBILE_QUERY).matches,
  );

  useEffect(() => {
    if (typeof matchMedia === "undefined") return;
    const mq = matchMedia(MOBILE_QUERY);
    const onChange = () => setIsMobile(mq.matches);
    onChange();
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  return isMobile;
}
