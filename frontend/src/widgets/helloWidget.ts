/**
 * Hello-world widget plugin (T03.W1 proof-of-concept).
 *
 * A self-contained widget delivered as iframe `srcDoc`. It speaks the widget side
 * of the contract in `contract.ts`:
 *   - posts `widget:ready` on load,
 *   - renders the `props`/`theme` from `widget:init`,
 *   - requests a slot height via `widget:resize`,
 *   - exercises a capability-scoped `widget:call` ("read:conversation") and shows
 *     the host's response — demonstrating the round-trip and the deny path.
 *
 * It uses only postMessage; it has no access to the host origin (sandboxed).
 */
export const HELLO_WIDGET_SRCDOC = /* html */ `<!doctype html>
<html>
  <head><meta charset="utf-8" /></head>
  <body style="margin:0;font:14px system-ui,sans-serif">
    <div id="root" style="padding:12px;border-radius:8px"></div>
    <script>
      var root = document.getElementById("root");
      var seq = 0;
      var pending = {};

      function send(msg) { parent.postMessage(msg, "*"); }

      function call(capability, method, params) {
        return new Promise(function (resolve, reject) {
          var requestId = "req-" + ++seq;
          pending[requestId] = { resolve: resolve, reject: reject };
          send({ type: "widget:call", requestId: requestId, capability: capability, method: method, params: params || {} });
        });
      }

      function render(state) {
        var dark = state.theme === "dark";
        root.style.background = dark ? "#1f2933" : "#eef2ff";
        root.style.color = dark ? "#e4e7eb" : "#1e293b";
        root.innerHTML =
          "<strong>👋 " + (state.greeting || "Hello") + "</strong>" +
          "<div style='margin-top:6px;font-size:12px;opacity:.8'>widget id: " + state.widgetId + "</div>" +
          "<div id='cap' style='margin-top:8px;font-size:12px'></div>";
        // After first paint, ask the host for our slot height and try a host call.
        send({ type: "widget:resize", height: root.scrollHeight + 24 });
        var cap = document.getElementById("cap");
        call("read:conversation", "summary", {})
          .then(function (data) { cap.textContent = "read:conversation → " + JSON.stringify(data); })
          .catch(function (err) { cap.textContent = "read:conversation denied: " + err.message; });
      }

      window.addEventListener("message", function (event) {
        var msg = event.data;
        if (!msg || typeof msg !== "object") return;
        if (msg.type === "widget:init") {
          render({ widgetId: msg.widgetId, theme: msg.theme, greeting: (msg.props && msg.props.greeting) });
        } else if (msg.type === "widget:response") {
          var p = pending[msg.requestId];
          if (!p) return;
          delete pending[msg.requestId];
          msg.ok ? p.resolve(msg.data) : p.reject(new Error(msg.error || "call failed"));
        }
      });

      send({ type: "widget:ready" });
    </script>
  </body>
</html>`;
