import"./modulepreload-polyfill-B5Qt9EMX.js";import{r as p,j as o,c as b}from"./index-D2InKa6S.js";const x=`<!doctype html>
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
    <\/script>
  </body>
</html>`;function I(r){if(typeof r!="object"||r===null)return!1;const s=r.type;return s==="widget:ready"||s==="widget:resize"||s==="widget:call"||s==="widget:event"}const E=async r=>{throw new Error(`capability not granted: ${r}`)};function j({descriptor:r,theme:s="light",context:n,onCall:u=E,className:h}){const g=p.useRef(null),{manifest:t,props:f}=r,[w,v]=p.useState(t.initialHeight??120),m=t.entryUrl?new URL(t.entryUrl).origin:null;return p.useEffect(()=>{function i(d){var e,c;(c=(e=g.current)==null?void 0:e.contentWindow)==null||c.postMessage(d,"*")}async function a(d){var c;if(d.source!==((c=g.current)==null?void 0:c.contentWindow)||m!==null&&d.origin!==m)return;const e=d.data;if(I(e))switch(e.type){case"widget:ready":i({type:"widget:init",widgetId:t.id,props:f??{},capabilities:t.capabilities,theme:s}),n&&i({type:"widget:context",context:n});break;case"widget:resize":v(Math.max(40,Math.min(2e3,e.height)));break;case"widget:call":{if(!t.capabilities.includes(e.capability)){i({type:"widget:response",requestId:e.requestId,ok:!1,error:`capability not granted: ${e.capability}`});return}try{const l=await u(e.capability,e.method,e.params??{});i({type:"widget:response",requestId:e.requestId,ok:!0,data:l})}catch(l){i({type:"widget:response",requestId:e.requestId,ok:!1,error:l instanceof Error?l.message:String(l)})}break}}}return window.addEventListener("message",a),()=>window.removeEventListener("message",a)},[t,f,s,n,u,m]),p.useEffect(()=>{var i,a;n&&((a=(i=g.current)==null?void 0:i.contentWindow)==null||a.postMessage({type:"widget:context",context:n},"*"))},[n]),o.jsx("iframe",{ref:g,title:t.name,sandbox:"allow-scripts",src:t.entryUrl,srcDoc:t.entryUrl?void 0:t.srcDoc,className:h,style:{width:"100%",height:w,border:"0",display:"block"}})}const q={manifest:{id:"hello-world",name:"Hello World",srcDoc:x,capabilities:["read:conversation","ui:resize"],initialHeight:100},props:{greeting:"Hello from the host"}},k=async(r,s)=>{if(r==="read:conversation"&&s==="summary")return{subject:"Demo thread",messageCount:3};throw new Error(`unhandled ${r}.${s}`)};function H(){return o.jsxs("div",{style:{maxWidth:480,margin:"40px auto",fontFamily:"system-ui"},children:[o.jsx("h2",{style:{fontSize:16},children:"Widget slot — sandboxed PoC"}),o.jsx("div",{style:{border:"1px solid #cbd5e1",borderRadius:8,overflow:"hidden"},children:o.jsx(j,{descriptor:q,onCall:k,theme:"light"})})]})}const y=document.getElementById("widget-dev-root");y&&b.createRoot(y).render(o.jsx(H,{}));
//# sourceMappingURL=widget-dev-Bo6xegCE.js.map
