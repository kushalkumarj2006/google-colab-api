/* API keys page: list, create (label + optional expiry), delete. */
"use strict";

const $ = (sel) => document.querySelector(sel);

requireAuth();
initTopbar();
initSiteOnlyBanner();

const isAccount = (store.meta || {}).account === "password";

async function loadKeys() {
  const list = $("#key-list");
  list.innerHTML = "";
  if (!isAccount) {
    $("#keys-locked").classList.remove("hidden");
    $("#create-form").classList.add("hidden");
    return;
  }
  $("#keys-locked").classList.add("hidden");
  $("#create-form").classList.remove("hidden");
  let keys = [];
  try {
    keys = await api("/account/keys");
  } catch (e) {
    if (e.message !== "unauthorized") list.innerHTML = `<p class="empty">${e.message}</p>`;
    return;
  }
  if (!keys.length) {
    list.innerHTML = '<p class="empty">No keys yet. Create one above.</p>';
    return;
  }
  for (const k of keys) {
    const item = document.createElement("div");
    item.className = "rowitem";
    const main = document.createElement("div");
    main.className = "main";
    const title = document.createElement("div");
    title.className = "title";
    title.textContent = k.key_prefix + "…";
    const metaLine = document.createElement("div");
    metaLine.className = "meta";
    const bits = [k.label || "default"];
    bits.push(k.expires_at ? `expires ${fmtTime(k.expires_at)}` : "no expiry");
    bits.push(`created ${fmtTime(k.created_at)}`);
    if (k.last_used_at) bits.push(`last used ${fmtTime(k.last_used_at)}`);
    metaLine.textContent = bits.join(" · ");
    main.append(title, metaLine);
    const actions = document.createElement("div");
    actions.className = "actions";
    const del = document.createElement("button");
    del.className = "btn danger sm";
    del.textContent = "Delete";
    del.addEventListener("click", async () => {
      const isCurrent = !!(store.key && store.key.startsWith(k.key_prefix));
      const msg = isCurrent
        ? `Delete the key "${k.key_prefix}…"? This browser is signed in with it — deleting it signs you out immediately.`
        : `Delete the key "${k.key_prefix}…"? Applications using it stop working immediately.`;
      if (!confirm(msg)) return;
      try {
        await api(`/account/keys/${k.id}`, { method: "DELETE" });
        toast("Key deleted.");
        loadKeys();
      } catch (e2) {
        toast(e2.message, true);
      }
    });
    actions.appendChild(del);
    item.append(main, actions);
    list.appendChild(item);
  }
}

$("#create-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const label = $("#key-label").value.trim() || "default";
  let expires_at = null;
  if ($("#key-expiry").value) expires_at = new Date($("#key-expiry").value).getTime() / 1000;
  const btn = $("#btn-create-key");
  btn.disabled = true;
  try {
    const r = await api("/account/keys", { method: "POST", body: { label, expires_at } });
    $("#key-created").classList.remove("hidden");
    $("#key-created-value").textContent = r.api_key;
    $("#key-label").value = "";
    $("#key-expiry").value = "";
    loadKeys();
  } catch (e2) {
    toast(e2.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("#btn-copy-key").addEventListener("click", async () => {
  const value = $("#key-created-value").textContent;
  try {
    await navigator.clipboard.writeText(value);
    toast("Copied to clipboard.");
  } catch {
    toast("Copy failed — select the key manually.", true);
  }
});

loadKeys();
