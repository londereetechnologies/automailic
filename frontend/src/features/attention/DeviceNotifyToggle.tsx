import { useState } from "react";

import { getNotifier, isNotifyEnabled, setNotifyEnabled, type NotifyPermission } from "@/lib/notify";

// Turns device notifications on or off for this browser, installed app or desktop window.
// The permission prompt has to come from a tap, so this is the only place that asks.
// What gets notified, and when, lives in useAlertStream + lib/notify.ts.
export function DeviceNotifyToggle() {
  const notifier = getNotifier();
  const [permission, setPermission] = useState<NotifyPermission>(() => notifier.permission());
  const [enabled, setEnabled] = useState<boolean>(() => isNotifyEnabled());

  if (permission === "unsupported") return null;

  async function turnOn() {
    const result = permission === "granted" ? "granted" : await notifier.requestPermission();
    setPermission(result);
    if (result === "granted") {
      setNotifyEnabled(true);
      setEnabled(true);
    }
  }

  function turnOff() {
    setNotifyEnabled(false);
    setEnabled(false);
  }

  return (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-stone-200 bg-stone-50 px-3 py-2">
      <p className="text-sm text-ink">
        {enabled
          ? "Notifications are on for this device."
          : permission === "denied"
            ? "Notifications are blocked for this site. Allow them in your browser or system settings."
            : "Get a notification here when something needs you."}
      </p>
      {permission === "denied" ? null : enabled ? (
        <button
          type="button"
          className="min-h-[36px] text-xs font-medium text-accent hover:underline"
          onClick={turnOff}
        >
          Turn off
        </button>
      ) : (
        <button
          type="button"
          className="min-h-[36px] rounded-full bg-accent px-3 py-1 text-xs font-semibold text-on-accent"
          onClick={() => void turnOn()}
        >
          Turn on
        </button>
      )}
    </div>
  );
}
