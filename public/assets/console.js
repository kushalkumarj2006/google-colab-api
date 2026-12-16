/* Console: sessions, streaming notebook, install, drive mount, files, activity. */
"use strict";

const $ = (sel) => document.querySelector(sel);

requireAuth();
initTopbar();
initSiteOnlyBanner();

const state = {
  sessions: [],
  active: null,
  cells: [],
};

/* ---------- sessions ---------- */

async function loadSessions() {
  try {
    state.sessions = await api("/sessions");
  } catch (e) {
    if (e.message !== "unauthorized") toast(e.message, true);
    state.sessions = [];
  }
  const sel = $("#session-select");
  sel.innerHTML = "";
  if (!state.sessions.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "No sessions — create one below";
    sel.appendChild(opt);
    state.active = null;
  } else {
    if (!state.active || !state.sessions.some((s) => s.name === state.active)) {
      state.active = state.sessions[0].name;
    }
    for (const s of state.sessions) {
      const opt = document.createElement("option");
      opt.value = s.name;
      opt.textContent = `${s.name} — ${s.hardware === "t4" ? "GPU T4" : "CPU"}`
        + (s.kernel_active ? " (kernel live)" : "");
      sel.appendChild(opt);
    }
    sel.value = state.active;
  }
  $("#nb-session").textContent = state.active ? `— ${state.active}` : "";
  $("#session-note").textContent = "";
  loadFiles();
}

$("#session-select").addEventListener("change", (e) => {
  state.active = e.target.value || null;
  $("#nb-session").textContent = state.active ? `— ${state.active}` : "";
  loadFiles();
});

$("#btn-new-session").addEventListener("click", async () => {
  const hardware = $("#new-hardware").value;
  const name = $("#new-name").value.trim() || undefined;
  const btn = $("#btn-new-session");
  btn.disabled = true;
  try {
    const s = await api("/sessions", { method: "POST", body: { hardware, name } });
    state.active = s.name;
    $("#new-name").value = "";
    await loadSessions();
    toast(`Session ${s.name} ready.`);
  } catch (e) {
    if (e.message !== "unauthorized") $("#session-note").textContent = e.message;
  } finally {
    btn.disabled = false;
  }
});

async function sessionAction(fn, okMsg) {
  try {
    const r = await fn();
    if (okMsg) toast(typeof okMsg === "function" ? okMsg(r) : okMsg);
    await loadSessions();
  } catch (e) {
    if (e.message !== "unauthorized") toast(e.message, true);
  }
}

$("#btn-restart-kernel").addEventListener("click", () => {
  if (!state.active) return toast("No session selected.", true);
  sessionAction(() => api(`/sessions/${state.active}/restart-kernel`, { method: "POST" }),
                "Kernel restarted — the next run starts fresh.");
});

$("#btn-keep-alive").addEventListener("click", () => {
  if (!state.active) return toast("No session selected.", true);
  sessionAction(() => api(`/sessions/${state.active}/keep-alive`, { method: "POST" }),
                (r) => (r.status === "ok" ? "Keep-alive ping sent." : "Ping failed; the session may still be alive."));
});

$("#btn-delete-session").addEventListener("click", () => {
  if (!state.active) return toast("No session selected.", true);
  const name = state.active;
  if (!confirm(`Delete session "${name}"? The VM is released immediately.`)) return;
  sessionAction(() => api(`/sessions/${name}`, { method: "DELETE" }), `Session ${name} deleted.`);
});

/* ---------- notebook cells ---------- */

function addCell(code = "") {
  state.cells.push({ code });
  renderCells();
}

function renderCells() {
  const wrap = $("#cells");
  wrap.innerHTML = "";
  state.cells.forEach((cell, i) => {
    const box = document.createElement("div");
    box.className = "cell";

    const ta = document.createElement("textarea");
    ta.value = cell.code;
    ta.spellcheck = false;
    ta.addEventListener("input", () => { cell.code = ta.value; });

    const bar = document.createElement("div");
    bar.className = "cellbar";
    const num = document.createElement("span");
    num.className = "num";
    num.textContent = `[${i + 1}]`;
    const spacer = document.createElement("span");
    spacer.className = "spacer";
    const run = document.createElement("button");
    run.className = "btn primary sm";
    run.textContent = "Run";
    run.addEventListener("click", () => runCell(i));
    const remove = document.createElement("button");
    remove.className = "btn subtle sm";
    remove.textContent = "Remove";
    remove.addEventListener("click", () => { state.cells.splice(i, 1); renderCells(); });
    bar.append(num, spacer, run, remove);

    const out = document.createElement("pre");
    out.className = "cellout";

    box.append(ta, out, bar);
    wrap.appendChild(box);
    cell.el = { ta, out, run, num };
  });
}

function appendAnsi(parent, text) {
  const colors = {
    30: "#1f2328", 31: "#cf222e", 32: "#1a7f37", 33: "#9a6700",
    34: "#0969da", 35: "#8250df", 36: "#1b7c83", 37: "#6e7781",
    90: "#6e7781", 91: "#cf222e", 92: "#1a7f37", 93: "#9a6700",
    94: "#0969da", 95: "#8250df", 96: "#1b7c83", 97: "#1f2328",
  };
  const re = /\x1b\[([0-9;]*)([A-Za-z])/g;
  let last = 0, color = null, bold = false, m;
  const emit = (chunk) => {
    if (!chunk) return;
    const span = document.createElement("span");
    if (color) span.style.color = color;
    if (bold) span.style.fontWeight = "600";
    span.textContent = chunk;
    parent.appendChild(span);
  };
  while ((m = re.exec(text))) {
    emit(text.slice(last, m.index));
    last = re.lastIndex;
    if (m[2] === "m") {
      const codes = m[1] ? m[1].split(";").map((n) => parseInt(n, 10)) : [0];
      for (const c of codes) {
        if (c === 0) { color = null; bold = false; }
        else if (c === 1) bold = true;
        else if (c === 22) bold = false;
        else if (c === 39) color = null;
        else if (colors[c]) color = colors[c];
      }
    }
  }
  emit(text.slice(last));
}

function appendOut(cell, text, cls = "") {
  if (!cls && text.includes("\x1b[")) {
    appendAnsi(cell.el.out, text);
  } else {
    const span = document.createElement("span");
    if (cls) span.className = cls;
    span.textContent = text;
    cell.el.out.appendChild(span);
  }
  cell.el.out.scrollTop = cell.el.out.scrollHeight;
}

function renderStreamOutput(out) {
  if (out.type === "stream") return out.text;
  if (out.type === "error") {
    return `\n${out.ename}: ${out.evalue}\n${(out.traceback || []).join("\n")}\n`;
  }
  if (out.data && out.data["text/plain"] !== undefined) return String(out.data["text/plain"]) + "\n";
  const mimes = out.data ? Object.keys(out.data).join(", ") : "";
  return `[${out.type}${mimes ? " — data: " + mimes : ""}]\n`;
}

async function runCell(i) {
  const cell = state.cells[i];
  if (!cell) return;
  if (!state.active) { toast("Create a session first.", true); return; }
  cell.el.out.innerHTML = "";
  cell.el.num.textContent = "running…";
  cell.el.run.disabled = true;
  try {
    const resp = await fetch(`/sessions/${state.active}/exec-stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-API-Key": store.key },
      body: JSON.stringify({ code: cell.code }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.error || `HTTP ${resp.status}`);
    }
    if (!resp.body) throw new Error("The server returned no stream.");
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    let exitCode = null;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        for (const line of chunk.split("\n")) {
          if (!line.startsWith("data: ")) continue;
          const ev = JSON.parse(line.slice(6));
          if (ev.type === "output") appendOut(cell, renderStreamOutput(ev.output));
          else if (ev.type === "done") exitCode = ev.exit_code;
          else if (ev.type === "error") appendOut(cell, `\nError (${ev.status}): ${ev.message}\n`, "err");
        }
      }
    }
    cell.el.num.textContent = exitCode ? `[${i + 1}] exit ${exitCode}` : `[${i + 1}]`;
    if (exitCode) appendOut(cell, `\nProcess exited with code ${exitCode}.\n`, "err");
  } catch (e) {
    if (e.message !== "unauthorized") appendOut(cell, `\n${e.message}\n`, "err");
  } finally {
    cell.el.run.disabled = false;
  }
}

$("#btn-add-cell").addEventListener("click", () => addCell(""));

$("#btn-run-all").addEventListener("click", async () => {
  for (let i = 0; i < state.cells.length; i++) {
    if (state.cells[i].code.trim()) await runCell(i);
  }
});

/* ---------- install + drive mount ---------- */

$("#btn-install").addEventListener("click", async () => {
  const pkgs = $("#install-pkgs").value.split(",").map((s) => s.trim()).filter(Boolean);
  if (!state.active) return toast("No session selected.", true);
  if (!pkgs.length) return toast("Enter at least one package.", true);
  const btn = $("#btn-install");
  btn.disabled = true;
  btn.textContent = "Installing…";
  try {
    const r = await api(`/sessions/${state.active}/install`, { method: "POST", body: { packages: pkgs } });
    toast(r.exit_code === 0 ? "Packages installed." : `Install exited with code ${r.exit_code}.`);
  } catch (e) {
    if (e.message !== "unauthorized") toast(e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "Install";
  }
});

$("#btn-drive-mount").addEventListener("click", async () => {
  if (!state.active) return toast("No session selected.", true);
  const status = $("#drive-mount-status");
  status.textContent = "Mounting…";
  try {
    const resp = await fetch(`/sessions/${state.active}/drive-mount`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-API-Key": store.key },
      body: JSON.stringify({}),
    });
    const r = await resp.json();
    if (resp.status === 202 && r.auth_url) {
      status.innerHTML = "";
      status.appendChild(document.createTextNode("Google Drive access is needed. "));
      const a = document.createElement("a");
      a.href = r.auth_url;
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = "Open the consent page";
      status.appendChild(a);
      status.appendChild(document.createTextNode(", grant access, then "));
      const retry = document.createElement("button");
      retry.className = "btn sm";
      retry.textContent = "Remount";
      retry.addEventListener("click", () => $("#btn-drive-mount").click());
      status.appendChild(retry);
      status.appendChild(document.createTextNode("."));
    } else if (r.status === "mounted") {
      status.textContent = "Google Drive is mounted at /content/drive.";
    } else {
      status.textContent = `Mount failed: ${r.message || resp.status}`;
    }
  } catch (e) {
    status.textContent = e.message;
  }
});

/* ---------- files ---------- */

let filesSeq = 0;
async function loadFiles() {
  const seq = ++filesSeq;
  const list = $("#file-list");
  if (!state.active) {
    list.innerHTML = '<p class="empty">No session selected.</p>';
    return;
  }
  let entries = [];
  try {
    const listing = await api(`/sessions/${state.active}/files?path=content`);
    entries = (listing && listing.content) || [];
  } catch {
    if (seq === filesSeq) list.innerHTML = '<p class="empty">Could not list files.</p>';
    return;
  }
  if (seq !== filesSeq) return;
  list.innerHTML = "";
  if (!entries.length) {
    list.innerHTML = '<p class="empty">The directory is empty.</p>';
    return;
  }
  for (const f of entries) {
    const item = document.createElement("div");
    item.className = "rowitem";
    const main = document.createElement("div");
    main.className = "main";
    const title = document.createElement("div");
    title.className = "title";
    title.textContent = f.name;
    const metaLine = document.createElement("div");
    metaLine.className = "meta";
    metaLine.textContent = f.type === "directory" ? "Folder" : "File";
    main.append(title, metaLine);
    item.appendChild(main);
    if (f.type !== "directory") {
      const actions = document.createElement("div");
      actions.className = "actions";
      const dl = document.createElement("button");
      dl.className = "btn subtle sm";
      dl.textContent = "Download";
      dl.addEventListener("click", () => downloadFile(f.name));
      const del = document.createElement("button");
      del.className = "btn danger sm";
      del.textContent = "Delete";
      del.addEventListener("click", () => {
        if (!confirm(`Delete ${f.name}?`)) return;
        sessionAction(() => api(`/sessions/${state.active}/files?path=content/${encodeURIComponent(f.name)}`,
                                { method: "DELETE" }), "File deleted.");
      });
      actions.append(dl, del);
      item.appendChild(actions);
    }
    list.appendChild(item);
  }
}

$("#btn-refresh-files").addEventListener("click", loadFiles);

$("#btn-upload").addEventListener("click", async () => {
  const input = $("#file-input");
  const file = input.files && input.files[0];
  if (!file) return toast("Choose a file first.", true);
  if (!state.active) return toast("No session selected.", true);
  const btn = $("#btn-upload");
  btn.disabled = true;
  try {
    const r = await api(`/sessions/${state.active}/files/upload?path=content/${encodeURIComponent(file.name)}`,
                        { method: "POST", rawBody: file,
                          headers: { "Content-Type": "application/octet-stream" } });
    toast(`Uploaded ${r.bytes.toLocaleString()} bytes.`);
    input.value = "";
    loadFiles();
  } catch (e) {
    if (e.message !== "unauthorized") toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
});

async function downloadFile(name) {
  try {
    const resp = await fetch(`/sessions/${state.active}/files/content?path=content/${encodeURIComponent(name)}`,
                             { headers: { "X-API-Key": store.key } });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    a.click();
    URL.revokeObjectURL(url);
  } catch (e) {
    toast(e.message, true);
  }
}

/* ---------- activity ---------- */

async function showInfo(promise) {
  const out = $("#info-output");
  out.textContent = "Loading…";
  try {
    const data = await promise;
    out.textContent = typeof data === "string" ? data : JSON.stringify(data, null, 2);
  } catch (e) {
    out.textContent = e.message;
  }
}

$("#btn-history").addEventListener("click", () => {
  if (!state.active) return toast("No session selected.", true);
  showInfo(api(`/sessions/${state.active}/history`));
});

$("#btn-export-ipynb").addEventListener("click", async () => {
  if (!state.active) return toast("No session selected.", true);
  try {
    const resp = await fetch(`/sessions/${state.active}/history/export?format=ipynb`,
                             { headers: { "X-API-Key": store.key } });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${state.active}.ipynb`;
    a.click();
    URL.revokeObjectURL(url);
  } catch (e) {
    toast(e.message, true);
  }
});

$("#btn-usage").addEventListener("click", () => showInfo(api("/usage")));

/* ---------- boot ---------- */

addCell("print('hello from your Colab VM')");
loadSessions();
