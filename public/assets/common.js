/* Colab API — shared client helpers (storage, API calls, nav, toast). */
"use strict";

const store = {
  get key() { return localStorage.getItem("colab_key"); },
  get meta() {
    try { return JSON.parse(localStorage.getItem("colab_meta") || "null"); }
    catch { return null; }
  },
  save(key, meta) {
    localStorage.setItem("colab_key", key);
    localStorage.setItem("colab_meta", JSON.stringify(meta));
  },
  clear() {
    localStorage.removeItem("colab_key");
    localStorage.removeItem("colab_meta");
  },
};

async function api(path, { method = "GET", body = null, rawBody = null, headers = {},
                          redirectOn401 = true } = {}) {
  const opts = { method, headers: { ...headers } };
  if (store.key) opts.headers["X-API-Key"] = store.key;
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  if (rawBody !== null) opts.body = rawBody;
  const resp = await fetch(path, opts);
  const ctype = resp.headers.get("content-type") || "";
  const payload = ctype.includes("application/json") ? await resp.json() : await resp.text();
  if (resp.status === 401) {
    if (redirectOn401) {
      store.clear();
      location.href = "/index.html?expired=1";
      throw new Error("unauthorized");
    }
    // Credential-check calls (login, password-confirmed actions) show the
    // server's message inline instead of being treated as an expired session.
    throw new Error((payload && payload.error) || "Invalid credentials.");
  }
  if (!resp.ok) {
    throw new Error((payload && payload.error) || `HTTP ${resp.status}`);
  }
  return payload;
}

let toastTimer = null;
function toast(msg, isError = false) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.className = isError ? "error" : "";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "hidden"; }, 4000);
}

function fmtTime(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString(undefined,
    { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function fmtDuration(seconds) {
  if (seconds == null) return "";
  seconds = Math.max(0, Math.round(seconds));
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${s}s`;
  return `${s}s`;
}

function requireAuth() {
  if (!store.key) location.replace("/index.html");
}

/* Top bar: renders account info + sign-out on every page that includes it. */
function initTopbar() {
  const meta = store.meta || {};
  const emailEl = document.getElementById("tb-email");
  const badgeEl = document.getElementById("tb-badge");
  if (emailEl) emailEl.textContent = meta.email || "";
  if (badgeEl) {
    if (meta.account === "site-only") {
      badgeEl.textContent = "site-only";
      badgeEl.className = "badge site";
    } else {
      badgeEl.textContent = "account";
      badgeEl.className = "badge";
    }
  }
  const out = document.getElementById("tb-signout");
  if (out) {
    out.addEventListener("click", async () => {
      try { await api("/auth", { method: "DELETE" }); } catch { /* key may be gone */ }
      store.clear();
      location.href = "/index.html";
    });
  }
}

/* Site-only countdown banner (console page). */
function initSiteOnlyBanner() {
  const banner = document.getElementById("site-banner");
  if (!banner) return;
  const meta = store.meta;
  if (!meta || meta.account !== "site-only") { banner.className = "hidden"; return; }
  const tick = () => {
    const left = (meta.expires_at || 0) - Date.now() / 1000;
    if (left <= 0) {
      store.clear();
      location.href = "/index.html?expired=1";
      return;
    }
    banner.className = "notice";
    banner.innerHTML = "";
    const strong = document.createElement("strong");
    strong.textContent = "Site-only session: ";
    banner.appendChild(strong);
    banner.appendChild(document.createTextNode(
      `everything — including active sessions — is deleted in ${fmtDuration(left)}. `));
    const link = document.createElement("a");
    link.href = "/account.html";
    link.textContent = "Set a password to make it permanent";
    banner.appendChild(link);
    banner.appendChild(document.createTextNode("."));
  };
  tick();
  setInterval(tick, 1000);
}

/* WebCrypto: PBKDF2-HMAC-SHA256 password derivation (matches the server's
   600k-iteration expectation; the server only ever sees the derived value). */
const KDF_ITERATIONS = 600000;

function bytesToB64Url(bytes) {
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function b64UrlToBytes(str) {
  const bin = atob(str.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
}

async function deriveKey(password, saltB64Url, iterations = KDF_ITERATIONS) {
  const km = await crypto.subtle.importKey("raw", new TextEncoder().encode(password),
                                           "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", salt: b64UrlToBytes(saltB64Url), iterations, hash: "SHA-256" },
    km, 256);
  return bytesToB64Url(new Uint8Array(bits));
}
