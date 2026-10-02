import { useEffect, useState } from "react";


// The height (px) currently occupied by the on-screen keyboard / browser UI, derived
// from the VisualViewport API: layout-viewport height minus the visible viewport (and
// its offset). 0 on desktop and whenever no keyboard is up.
//
// Backs T07.F5: a pinned footer (agent composer, DraftSurface actions) is lifted by this
// amount so it stays above the iOS keyboard, which `dvh` alone does not account for.
export function useVisualViewport(): number {
  const [keyboardInset, setKeyboardInset] = useState(0);

  useEffect(() => {
    const vv = window.visualViewport;
    if (!vv) return;
    const update = () => {
      const inset = window.innerHeight - vv.height - vv.offsetTop;
      setKeyboardInset(Math.max(0, Math.round(inset)));
    };
    update();
    vv.addEventListener("resize", update);
    vv.addEventListener("scroll", update);
    return () => {
      vv.removeEventListener("resize", update);
      vv.removeEventListener("scroll", update);
    };
  }, []);

  return keyboardInset;
}
