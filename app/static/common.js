/* Shared by the dashboard and the landing page; put in by page() in main.py. */
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

/* Copy to the clipboard. navigator.clipboard only exists on HTTPS pages and localhost,
   and the dashboard is usually opened over plain HTTP on the LAN, so fall back to
   copying from a hidden text field. Returns false if neither works. */
async function copyText(text){
  try{ if(navigator.clipboard && window.isSecureContext){ await navigator.clipboard.writeText(text); return true } }catch{}
  const ta = document.createElement("textarea");
  ta.value = text; ta.setAttribute("readonly", "");
  ta.style.cssText = "position:fixed;top:0;left:0;opacity:0;font-size:16px";  // 16px: no zoom on iOS
  document.body.appendChild(ta);
  ta.select(); ta.setSelectionRange(0, text.length);
  let ok = false;
  try{ ok = document.execCommand("copy") }catch{}
  ta.remove();
  return ok;
}
