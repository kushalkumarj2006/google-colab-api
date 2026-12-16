/* API explorer: endpoint reference + interactive try-it. */
"use strict";

const $ = (sel) => document.querySelector(sel);

requireAuth();
initTopbar();
initSiteOnlyBanner();

const ENDPOINTS = [
  { m: "GET", p: "/health", d: "Liveness probe. No authentication." },
  { m: "POST", p: "/auth/url", d: "Start the Google sign-in flow. Returns an auth_url and a state nonce.", body: {} },
  { m: "POST", p: "/auth/token", d: "Exchange the authorization code. New identity becomes a site-only session; a known account gets an API key.", body: { code: "", state: "" } },
  { m: "POST", p: "/auth/login/prep", d: "KDF salt and parameters for a password login. Same response for unknown emails.", body: { email: "" } },
  { m: "POST", p: "/auth/login", d: "Log in with email and derived password. Returns an API key.", body: { email: "", derived: "" } },
  { m: "GET", p: "/auth/whoami", d: "Account type, email and token expiry." },
  { m: "DELETE", p: "/auth", d: "Sign out: releases VMs. Account keys are revoked (account kept); site-only sessions are wiped." },
  { m: "POST", p: "/account/password", d: "Upgrade a site-only session to a permanent account. Send the browser-derived password material.", body: { salt: "", derived: "" } },
  { m: "GET", p: "/account/keys", d: "List your API keys (accounts only)." },
  { m: "POST", p: "/account/keys", d: "Create an API key. Shown once.", body: { label: "default", expires_at: null } },
  { m: "DELETE", p: "/account/keys/{key_id}", d: "Delete an API key by id." },
  { m: "POST", p: "/account/delete", d: "Delete your account, credentials and keys. Password verification required.", body: { derived: "" } },
  { m: "POST", p: "/sessions", d: "Create a session. hardware: cpu or t4.", body: { hardware: "cpu", name: null } },
  { m: "GET", p: "/sessions", d: "List sessions; reconciles with the server." },
  { m: "POST", p: "/sessions/recover", d: "Re-attach sessions and kernels; adopt untracked VMs.", body: { adopt: false } },
  { m: "GET", p: "/sessions/{name}", d: "Get one session." },
  { m: "DELETE", p: "/sessions/{name}", d: "Delete and release a session." },
  { m: "POST", p: "/sessions/{name}/restart-kernel", d: "Start a fresh kernel on the next run." },
  { m: "POST", p: "/sessions/{name}/exec", d: "Run code synchronously.", body: { code: "print('hello')", timeout: 30, env: null } },
  { m: "POST", p: "/sessions/{name}/exec-stream", d: "Run code with server-sent-event streaming.", body: { code: "print('hello')", timeout: 30, env: null } },
  { m: "POST", p: "/sessions/{name}/execute-notebook", d: "Execute the code cells of an .ipynb notebook.", body: { notebook: { cells: [] }, timeout: 30, stop_on_error: true } },
  { m: "POST", p: "/sessions/{name}/install", d: "Install packages on the VM.", body: { packages: ["six"] } },
  { m: "POST", p: "/sessions/{name}/drive-mount", d: "Mount Google Drive. 202 = consent needed, then call again.", body: { path: "/content/drive", force_remount: false } },
  { m: "POST", p: "/sessions/{name}/auth", d: "VM-side GCP authentication. The request blocks; poll auth/status for the URL.", body: null },
  { m: "GET", p: "/sessions/{name}/auth/status", d: "Poll the VM-auth consent URL." },
  { m: "POST", p: "/sessions/{name}/auth/complete", d: "Deliver the VM-auth code.", body: { code: "" } },
  { m: "POST", p: "/sessions/{name}/keep-alive", d: "Best-effort ping against idle reclamation." },
  { m: "GET", p: "/sessions/{name}/files", d: "List a directory.", query: { path: "content" } },
  { m: "PUT", p: "/sessions/{name}/files", d: "Upload a small file (base64 JSON).", body: { path: "content/f.txt", content_b64: "" } },
  { m: "POST", p: "/sessions/{name}/files/upload", d: "Streaming upload. Raw body = file bytes.", query: { path: "content/f.bin" } },
  { m: "GET", p: "/sessions/{name}/files/content", d: "Download a file.", query: { path: "content/f.txt" } },
  { m: "DELETE", p: "/sessions/{name}/files", d: "Delete a file.", query: { path: "content/f.txt" } },
  { m: "GET", p: "/sessions/{name}/history", d: "Event journal for the session." },
  { m: "GET", p: "/sessions/{name}/history/export", d: "Export the journal.", query: { format: "ipynb" } },
  { m: "POST", p: "/automation/run", d: "Ephemeral one-shot VM: provision, run, release.", body: { code: "print('hi')", hardware: "cpu", timeout: 30 } },
  { m: "GET", p: "/usage", d: "Compute-unit balance." },
];

let selected = null;

function renderEndpoints() {
  const list = $("#endpoint-list");
  list.innerHTML = "";
  for (const ep of ENDPOINTS) {
    const item = document.createElement("div");
    item.className = "rowitem endpoint" + (selected === ep ? " selected" : "");
    const chip = document.createElement("span");
    chip.className = `chip ${ep.m.toLowerCase()}`;
    chip.textContent = ep.m;
    const main = document.createElement("div");
    main.className = "main";
    const path = document.createElement("div");
    path.className = "path";
    path.textContent = ep.p;
    const desc = document.createElement("div");
    desc.className = "desc";
    desc.textContent = ep.d;
    main.append(path, desc);
    item.append(chip, main);
    item.addEventListener("click", () => { selected = ep; renderEndpoints(); renderTryIt(); });
    list.appendChild(item);
  }
}

function renderTryIt() {
  const ep = selected;
  if (!ep) return;
  $("#tryit").classList.remove("hidden");
  $("#tryit-empty").classList.add("hidden");
  $("#tryit-summary").textContent = `${ep.m} ${ep.p} — ${ep.d}`;
  const params = $("#tryit-params");
  params.innerHTML = "";
  for (const name of (ep.p.match(/\{(\w+)\}/g) || []).map((s) => s.slice(1, -1))) {
    const field = document.createElement("div");
    field.className = "field";
    field.style.margin = "0";
    field.style.flex = "1 1 140px";
    const label = document.createElement("label");
    label.textContent = name;
    const input = document.createElement("input");
    input.type = "text";
    input.dataset.param = name;
    input.value = name === "name" ? "" : "";
    field.append(label, input);
    params.appendChild(field);
  }
  for (const [qname, qval] of Object.entries(ep.query || {})) {
    const field = document.createElement("div");
    field.className = "field";
    field.style.margin = "0";
    field.style.flex = "1 1 140px";
    const label = document.createElement("label");
    label.textContent = `?${qname}`;
    const input = document.createElement("input");
    input.type = "text";
    input.dataset.query = qname;
    input.value = qval;
    field.append(label, input);
    params.appendChild(field);
  }
  $("#tryit-body").value = ep.body !== null && ep.body !== undefined
    ? JSON.stringify(ep.body, null, 2) : "";
  $("#tryit-response").textContent = "";
}

$("#btn-tryit-send").addEventListener("click", async () => {
  const ep = selected;
  if (!ep) return;
  let path = ep.p;
  const query = new URLSearchParams();
  for (const input of document.querySelectorAll("#tryit-params input")) {
    if (input.dataset.param) {
      path = path.replace(`{${input.dataset.param}}`, encodeURIComponent(input.value));
    }
    if (input.dataset.query && input.value) query.set(input.dataset.query, input.value);
  }
  if ([...query].length) path += (path.includes("?") ? "&" : "?") + query.toString();
  let body = null;
  const bodyText = $("#tryit-body").value.trim();
  if (bodyText) {
    try { body = JSON.parse(bodyText); }
    catch { toast("The request body must be valid JSON.", true); return; }
  }
  const out = $("#tryit-response");
  out.textContent = "Sending…";
  try {
    const opts = { method: ep.m };
    if (store.key) opts.headers = { "X-API-Key": store.key };
    if (body !== null && ep.m !== "GET") {
      opts.headers = { ...(opts.headers || {}), "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const text = await resp.text();
    let pretty = text;
    try { pretty = JSON.stringify(JSON.parse(text), null, 2); } catch { /* not JSON */ }
    out.textContent = `HTTP ${resp.status}\n\n${pretty}`;
  } catch (e) {
    out.textContent = String(e);
  }
});

renderEndpoints();
