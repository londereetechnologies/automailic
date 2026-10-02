/**
 * Widget-slot dev harness (T03.W1 PoC).
 *
 * Mounts a <WidgetSlot> rendering the hello-world widget in a real sandboxed
 * iframe, with a host call handler that grants `read:conversation`. Open via
 * http://localhost:5173/widget-dev.html (npm run dev).
 */
import { createRoot } from "react-dom/client";

import "../index.css";
import { type WidgetCallHandler, type WidgetDescriptor } from "./contract";
import { HELLO_WIDGET_SRCDOC } from "./helloWidget";
import { WidgetSlot } from "./WidgetSlot";

const descriptor: WidgetDescriptor = {
  manifest: {
    id: "hello-world",
    name: "Hello World",
    srcDoc: HELLO_WIDGET_SRCDOC,
    capabilities: ["read:conversation", "ui:resize"],
    initialHeight: 100,
  },
  props: { greeting: "Hello from the host" },
};

// Host grants read:conversation; returns a stubbed summary. tool:invoke would be
// rejected here because it is not in the manifest's capability grant.
const onCall: WidgetCallHandler = async (capability, method) => {
  if (capability === "read:conversation" && method === "summary") {
    return { subject: "Demo thread", messageCount: 3 };
  }
  throw new Error(`unhandled ${capability}.${method}`);
};

function Harness() {
  return (
    <div style={{ maxWidth: 480, margin: "40px auto", fontFamily: "system-ui" }}>
      <h2 style={{ fontSize: 16 }}>Widget slot — sandboxed PoC</h2>
      <div style={{ border: "1px solid #cbd5e1", borderRadius: 8, overflow: "hidden" }}>
        <WidgetSlot descriptor={descriptor} onCall={onCall} theme="light" />
      </div>
    </div>
  );
}

const el = document.getElementById("widget-dev-root");
if (el) createRoot(el).render(<Harness />);
