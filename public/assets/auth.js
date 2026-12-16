/* Sign-in page: Google copy-paste flow + email/password login. */
"use strict";

const $ = (sel) => document.querySelector(sel);

function showError(el, msg) {
  el.textContent = msg;
  el.classList.remove("hidden");
}

function renderSignedInState() {
  const signedIn = !!store.key;
  $("#signed-in").classList.toggle("hidden", !signedIn);
  $("#signed-out").classList.toggle("hidden", signedIn);
}

$("#lnk-switch").addEventListener("click", (e) => {
  e.preventDefault();
  store.clear();
  renderSignedInState();
});

$("#btn-google").addEventListener("click", async () => {
  try {
    const r = await api("/auth/url", { method: "POST" });
    window.__authState = r.state;
    const link = $("#auth-link");
    link.href = r.auth_url;
    link.textContent = r.auth_url.length > 70 ? r.auth_url.slice(0, 70) + "…" : r.auth_url;
    link.title = r.auth_url;
    $("#google-flow").classList.remove("hidden");
    $("#auth-code").focus();
  } catch (e) {
    toast(e.message, true);
  }
});

$("#btn-exchange").addEventListener("click", async () => {
  const code = $("#auth-code").value.trim();
  const errEl = $("#exchange-error");
  errEl.classList.add("hidden");
  if (!code || !window.__authState) {
    showError(errEl, "Paste the authorization code first.");
    return;
  }
  const btn = $("#btn-exchange");
  btn.disabled = true;
  try {
    const r = await api("/auth/token", { method: "POST", body: { code, state: window.__authState } });
    window.__authState = null;
    if (r.account === "password") {
      store.save(r.api_key, { account: "password", email: r.email });
      location.href = "/console.html";
    } else {
      store.save(r.site_token, { account: "site-only", email: r.email, expires_at: r.expires_at });
      location.href = "/account.html?setup=1";
    }
  } catch (e) {
    if (e.message !== "unauthorized") showError(errEl, e.message);
  } finally {
    btn.disabled = false;
  }
});

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const email = $("#login-email").value.trim();
  const password = $("#login-password").value;
  const errEl = $("#login-error");
  errEl.classList.add("hidden");
  const btn = $("#btn-login");
  btn.disabled = true;
  try {
    const prep = await api("/auth/login/prep", { method: "POST", body: { email } });
    const derived = await deriveKey(password, prep.salt, prep.iterations || KDF_ITERATIONS);
    const r = await api("/auth/login", { method: "POST", body: { email, derived },
                                          redirectOn401: false });
    store.save(r.api_key, { account: "password", email: r.email });
    location.href = "/console.html";
  } catch (e) {
    if (e.message !== "unauthorized") showError(errEl, e.message);
  } finally {
    btn.disabled = false;
  }
});

if (new URLSearchParams(location.search).get("expired")) {
  toast("Your session ended. Sign in again.", true);
}
renderSignedInState();
