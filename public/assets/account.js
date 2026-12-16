/* Account page: site-only password setup, or permanent-account info + deletion. */
"use strict";

const $ = (sel) => document.querySelector(sel);

requireAuth();
initTopbar();
initSiteOnlyBanner();

const meta = store.meta || {};

function showError(el, msg) {
  el.textContent = msg;
  el.classList.remove("hidden");
}

if (meta.account === "site-only") {
  $("#setup-card").classList.remove("hidden");
  $("#setup-email").textContent = meta.email || "you";

  $("#setup-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const pw = $("#pw-new").value;
    const confirm = $("#pw-confirm").value;
    const errEl = $("#setup-error");
    errEl.classList.add("hidden");
    if (pw.length < 8) return showError(errEl, "Password must be at least 8 characters.");
    if (pw !== confirm) return showError(errEl, "Passwords do not match.");
    const btn = $("#btn-set-password");
    btn.disabled = true;
    btn.textContent = "Creating account…";
    try {
      const saltBytes = crypto.getRandomValues(new Uint8Array(16));
      const salt = bytesToB64Url(saltBytes);
      const derived = await deriveKey(pw, salt, KDF_ITERATIONS);
      const r = await api("/account/password", { method: "POST", body: { salt, derived } });
      store.save(r.api_key, { account: "password", email: r.email });
      toast("Account created. Your first API key is active.");
      setTimeout(() => { location.href = "/keys.html"; }, 900);
    } catch (e2) {
      if (e2.message !== "unauthorized") showError(errEl, e2.message);
      btn.disabled = false;
      btn.textContent = "Create account";
    }
  });
} else {
  $("#account-card").classList.remove("hidden");
  $("#acct-email").textContent = meta.email || "";

  $("#delete-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const password = $("#del-password").value;
    const errEl = $("#delete-error");
    errEl.classList.add("hidden");
    if (!confirm("This deletes your account, credentials and API keys, and releases all "
                 + "running sessions. Continue?")) return;
    const btn = $("#btn-delete-account");
    btn.disabled = true;
    try {
      const prep = await api("/auth/login/prep", { method: "POST", body: { email: meta.email } });
      const derived = await deriveKey(password, prep.salt, prep.iterations || KDF_ITERATIONS);
      await api("/account/delete", { method: "POST", body: { derived },
                                     redirectOn401: false });
      store.clear();
      toast("Account deleted.");
      setTimeout(() => { location.href = "/index.html"; }, 900);
    } catch (e2) {
      if (e2.message !== "unauthorized") showError(errEl, e2.message);
      btn.disabled = false;
    }
  });
}
