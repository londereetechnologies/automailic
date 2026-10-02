/**
 * Wrap an approval preview's (already server-sanitized) outbound HTML in the same locked-down
 * display document the inbound-mail frame uses (html_email.build_display_document): a strict
 * CSP whose only runnable script is a per-render-nonce'd resize shim, so the shared
 * EmailBodyFrame (sandboxed, opaque origin) can size itself to the message. Links open in a
 * new tab. Nothing in the body can execute or reach the app.
 */

function nonce(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function resizeShim(n: string): string {
  return (
    `<script nonce="${n}">` +
    "(function(){function p(){" +
    "var d=document.documentElement,b=document.body;" +
    "var h=Math.max(d?d.scrollHeight:0,b?b.scrollHeight:0,b?b.offsetHeight:0,d?d.offsetHeight:0);" +
    "parent.postMessage({source:'automailic-email-frame',height:h},'*');}" +
    "window.addEventListener('load',p);window.addEventListener('resize',p);" +
    "if(window.ResizeObserver){try{new ResizeObserver(p).observe(document.documentElement);}catch(e){}}" +
    "p();})();" +
    "</script>"
  );
}

export function buildPreviewDocument(bodyHtml: string): string {
  const n = nonce();
  const csp =
    "default-src 'none'; " +
    `script-src 'nonce-${n}'; ` +
    "img-src data:; style-src 'unsafe-inline'; font-src data:; form-action 'none'; base-uri 'none'";
  return (
    "<!doctype html><html><head>" +
    `<meta http-equiv="Content-Security-Policy" content="${csp}">` +
    '<meta name="referrer" content="no-referrer">' +
    '<meta name="viewport" content="width=device-width, initial-scale=1">' +
    '<base target="_blank">' +
    "<style>body{margin:12px 14px;font:14px/1.5 -apple-system,'Segoe UI',system-ui,sans-serif;color:#1c2026;background:#fff}" +
    "blockquote{color:#555}img{max-width:100%}</style>" +
    "</head><body>" +
    bodyHtml +
    resizeShim(n) +
    "</body></html>"
  );
}
