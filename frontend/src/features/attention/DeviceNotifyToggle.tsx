import { useEffect, useState } from "react";

import { getNotifier, isNotifyEnabled, setNotifyEnabled, type NotifyPermission } from "@/lib/notify";
import { sendTestPush, subscribeDevicePush, unsubscribeDevicePush } from "@/lib/push";

// Turns device notifications on or off for this browser, installed app or desktop window.
// The permission prompt has to come from a tap, so this is the only place that asks.
// On: in-page notifications while the app is open (useAlertStream + lib/notify.ts) and, where
// the browser supports it, Web Push so alerts arrive while the app is closed (lib/push.ts).
export function DeviceNotifyToggle({ tenantId }: { tenantId: string }) {
  const notifier = getNotifier();
  const [permission, setPermission] = useState<NotifyPermission>(() => notifier.permission());
  const [enabled, setEnabled] = useState<boolean>(() => isNotifyEnabled());
  // null while unknown; false when this browser can't receive pushes (then: only while open).
  const [pushOn, setPushOn] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [testResult, setTestResult] = useState<string | null>(null);

  // Already on from an earlier visit: keep the server's copy of the subscription current.
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    void subscribeDevicePush(tenantId).then((ok) => {
      if (!cancelled) setPushOn(ok);
    });
    return () => {
      cancelled = true;
    };
  }, [enabled, tenantId]);

  if (permission === "unsupported") return null;

  async function turnOn() {
    setBusy(true);
    try {
      const result = permission === "granted" ? "granted" : await notifier.requestPermission();
      setPermission(result);
      if (result === "granted") {
        setNotifyEnabled(true);
        setEnabled(true);
      }
    } finally {
      setBusy(false);
    }
  }

  async function turnOff() {
    setBusy(true);
    setNotifyEnabled(false);
    setEnabled(false);
    setPushOn(null);
    setTestResult(null);
    try {
      await unsubscribeDevicePush(tenantId);
    } finally {
      setBusy(false);
    }
  }

  async function test() {
    setTestResult("Sending…");
    const result = await sendTestPush(tenantId);
    setTestResult(
      result === "sent"
        ? "Sent. It should appear in a few seconds."
        : result === "gone"
          ? "This device's subscription expired. Turn notifications off and on again."
          : "Couldn't send a test notification.",
    );
  }

  const message = enabled
    ? pushOn === true
      ? "Notifications are on for this device, even when the app is closed."
      : pushOn === false
        ? "Notifications are on for this device while the app is open."
        : "Notifications are on for this device."
    : permission === "denied"
      ? "Notifications are blocked for this site. Allow them in your browser or system settings."
      : "Get a notification here when something needs you.";

  return (
    <div className="flex flex-col gap-1 rounded-lg border border-stone-200 bg-stone-50 px-3 py-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm text-ink">{message}</p>
        {permission === "denied" ? null : enabled ? (
          <div className="flex items-center gap-3">
            {pushOn ? (
              <button
                type="button"
                className="min-h-[36px] text-xs font-medium text-accent hover:underline"
                onClick={() => void test()}
              >
                Send a test
              </button>
            ) : null}
            <button
              type="button"
              className="min-h-[36px] text-xs font-medium text-accent hover:underline disabled:opacity-50"
              disabled={busy}
              onClick={() => void turnOff()}
            >
              Turn off
            </button>
          </div>
        ) : (
          <button
            type="button"
            className="min-h-[36px] rounded-full bg-accent px-3 py-1 text-xs font-semibold text-on-accent disabled:opacity-50"
            disabled={busy}
            onClick={() => void turnOn()}
          >
            Turn on
          </button>
        )}
      </div>
      {testResult ? <p className="text-xs text-muted">{testResult}</p> : null}
    </div>
  );
}
