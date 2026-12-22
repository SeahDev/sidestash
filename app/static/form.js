/* For the unlock and password pages. */
const $ = id => document.getElementById(id), form = $("form"), button = form.querySelector("button");
const fail = text => { $("err").textContent = text; $("err").hidden = !text };
async function call(path, opts = {}) {
  const r = await fetch(path, {...opts, headers: {"X-Sidestash": "1", "Content-Type": "application/json"}});
  if (r.status === 401) { location.href = "/login"; throw new Error("Signed out") }
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(body.detail || "Something went wrong. Try again."), {body});
  return body;
}
