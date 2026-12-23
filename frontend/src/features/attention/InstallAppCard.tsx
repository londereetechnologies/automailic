import { useEffect, useState } from "react";

import { installState, onInstallChange, promptInstall, type InstallState } from "@/lib/install";

const DISMISSED_KEY = "automailic.install.dismissed";

function wasDismissed(): boolean {
  try {
    return window.localStorage.getItem(DISMISSED_KEY) === "1";
  } catch {
    return false;
  }
}

// Offers to install Automailic as an app on this device (lib/install.ts). On Android and
// desktop Chrome/Edge it opens the browser's own install dialog. On iPhone and iPad it explains
// Safari's Share menu, since that's also what turns on notifications there. Hidden once
// installed, when the browser can't install, or after "Not now".
export function InstallAppCard() {
  const [state, setState] = useState<InstallState>(() => installState());
  const [dismissed, setDismissed] = useState<boolean>(() => wasDismissed());

  useEffect(() => onInstallChange(() => setState(installState())), []);

  if (dismissed || state === "installed" || state === "unavailable") return null;

  function notNow() {
    try {
      window.localStorage.setItem(DISMISSED_KEY, "1");
    } catch {
      /* private mode: hide for this visit only */
    }
    setDismissed(true);
  }

  const device = /iPad/.test(navigator.userAgent) || (navigator.maxTouchPoints > 1 && /Macintosh/.test(navigator.userAgent))
    ? "iPad"
    : "iPhone";

  return (
    <div className="flex flex-col gap-1 rounded-lg border border-stone-200 bg-stone-50 px-3 py-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        {state === "ios" ? (
          <p className="text-sm text-ink">
            To get notifications on this {device}, add Automailic to your Home Screen: tap{" "}
            <span className="font-medium">Share</span>, then{" "}
            <span className="font-medium">Add to Home Screen</span>.
          </p>
        ) : (
          <p className="text-sm text-ink">Install Automailic on this device. It opens in its own window and can notify you.</p>
        )}
        <div className="flex items-center gap-3">
          <button
            type="button"
            className="min-h-[36px] text-xs font-medium text-accent hover:underline"
            onClick={notNow}
          >
            Not now
          </button>
          {state === "available" ? (
            <button
              type="button"
              className="min-h-[36px] rounded-full bg-accent px-3 py-1 text-xs font-semibold text-on-accent"
              onClick={() => void promptInstall().then(() => setState(installState()))}
            >
              Install
            </button>
          ) : null}
        </div>
      </div>
    </div>
  );
}
