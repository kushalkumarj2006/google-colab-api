/* Live browser E2E — Run 2 (Post-fix, complete)
 * Every page, CPU + T4 exec, files, install, history/export/usage,
 * drive-mount, explorer, key CRUD + delete ALL keys, inline wrong-password
 * handling (login + delete), then DELETE account with 2 live VMs and
 * full D1/KV cleanup checks.
 */

const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");

const BASE = "https://google-colab-api.ntwk.workers.dev";
const EMAIL = "kushalkumarj38@gmail.com";
const PASSWORD = "BrowserTest!2345";
const SHOT_DIR = "/kaggle/working/OCMobile/1612260246PM/site-preview/live";
const TMP = "/tmp/opencode/pw-live";
const RESULT_FILE = "/tmp/opencode/pw_phaseC2.json";
const NS = "986925edd09b48b3b2022b758a5d0626";
const DB = "17bfccff-e01b-496a-b148-61f6f6a0abe8";
const CF_ACCT = process.env.CF_ACCOUNT_ID;
const CF_TOKEN = process.env.CF_API_TOKEN;

fs.mkdirSync(SHOT_DIR, { recursive: true });
fs.mkdirSync(TMP, { recursive: true });

const checks = [];
let failures = 0;
function check(name, cond, detail = "") {
  const pass = !!cond;
  if (!pass) failures++;
  checks.push({ name, pass, detail: String(detail).slice(0, 600) });
  console.log(`${pass ? "PASS" : "FAIL"}  ${name}${detail ? "  — " + String(detail).slice(0, 220) : ""}`);
}

async function apiFromPage(page, method, p, { key, body } = {}) {
  return page.evaluate(async ({ method, p, key, body }) => {
    const headers = {};
    if (key) headers["X-API-Key"] = key;
    if (body != null) headers["Content-Type"] = "application/json";
    const r = await fetch(p, { method, headers, body: body != null ? JSON.stringify(body) : undefined });
    const text = await r.text();
    let data = null;
    try { data = JSON.parse(text); } catch { data = text; }
    return { status: r.status, data };
  }, { method, p, key, body });
}

async function cf(method, p, body) {
  if (!CF_ACCT || !CF_TOKEN) throw new Error("CF creds missing");
  const resp = await fetch(`https://api.cloudflare.com/client/v4/accounts/${CF_ACCT}${p}`, {
    method,
    headers: { Authorization: `Bearer ${CF_TOKEN}`, "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  const j = await resp.json();
  if (!resp.ok || !j.success) throw new Error(`CF ${p} -> ${resp.status} ${JSON.stringify(j.errors || j.messages)}`);
  return j;
}

async function d1(sql, params = []) {
  const j = await cf("POST", `/d1/database/${DB}/query`, { sql, params });
  return (j.result && j.result[0] && j.result[0].results) || [];
}

async function kvList(prefix) {
  const j = await cf("GET", `/storage/kv/namespaces/${NS}/keys?prefix=${encodeURIComponent(prefix)}&limit=1000`);
  return j.result || [];
}

async function pollUntil(fn, timeoutMs = 25000) {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    if (await fn()) return true;
    await new Promise((r) => setTimeout(r, 1000));
  }
  return false;
}

const uploadBytes = Buffer.alloc(1024);
for (let i = 0; i < uploadBytes.length; i++) uploadBytes[i] = (i * 37 + 11) % 256;
const uploadPath = path.join(TMP, "upload-demo.bin");
fs.writeFileSync(uploadPath, uploadBytes);

const save = (stage) => fs.writeFileSync(RESULT_FILE, JSON.stringify({ stage, failures, checks }, null, 2));

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, acceptDownloads: true });
  const page = await context.newPage();
  const problems = [];
  page.on("pageerror", (e) => problems.push(`pageerror: ${e.message}`));
  page.on("console", (m) => { if (m.type() === "error") problems.push(`console: ${m.text()}`); });
  const dialogs = [];
  page.on("dialog", async (d) => { dialogs.push(d.message()); await d.accept(); });
  const shots = [];
  const shot = async (name, opts = {}) => {
    const p = `${SHOT_DIR}/${name}.png`;
    await page.screenshot({ path: p, fullPage: true, ...opts });
    shots.push(p);
    return p;
  };
  const state = { uid: null, cpuName: null, gpuName: null, keysDeleted: 0, accountCopy: null, sessionsReleased: null };
  let fatal = null;

  try {
    // 1. Index page: fixed wrong-password UX + login
    await page.goto(`${BASE}/`, { waitUntil: "networkidle" });
    check("index page renders sign-in", (await page.title()).includes("Sign in") && await page.isVisible("#btn-google"),
          await page.title());
    await shot("d01-signin");

    await page.fill("#login-email", EMAIL);
    await page.fill("#login-password", "WrongPass!123");
    await page.click("#btn-login");
    await page.waitForSelector("#login-error:not(.hidden)", { timeout: 20000 });
    const errText = (await page.textContent("#login-error")).trim();
    const badLogin = await page.evaluate(() => ({
      url: location.pathname + location.search,
      key: localStorage.getItem("colab_key"),
      errVisible: !document.getElementById("login-error").classList.contains("hidden"),
    }));
    await shot("d02-signin-wrong-password-inline");
    check("wrong login password shows inline error and does NOT redirect/log out",
          /Invalid email or password/.test(errText) && badLogin.errVisible && badLogin.key === null &&
          (badLogin.url === "/" || badLogin.url === ""),
          `text="${errText}" state=${JSON.stringify(badLogin)}`);

    await page.fill("#login-password", PASSWORD);
    await page.click("#btn-login");
    await page.waitForURL((u) => u.pathname === "/console", { timeout: 60000 });
    await page.waitForSelector("#session-select");
    await page.waitForTimeout(1500);
    const ident = await page.evaluate(() => ({
      key: localStorage.getItem("colab_key"),
      meta: JSON.parse(localStorage.getItem("colab_meta") || "null"),
    }));
    await shot("d03-console-after-login");
    check("correct password login lands in console with gca_ key",
          ident.meta && ident.meta.account === "password" && ident.key && ident.key.startsWith("gca_") &&
          (await page.textContent("#tb-badge")).trim() === "account",
          `account=${ident.meta && ident.meta.account} badge=${await page.textContent("#tb-badge")}`);

    // 2. CPU session: exec, keep-alive, install, files, history, export, usage, errors, restart, drive
    let cpuName = null;
    {
      const sessList = await apiFromPage(page, "GET", "/sessions", { key: ident.key });
      check("GET /sessions works from browser", sessList.status === 200 && Array.isArray(sessList.data),
            `status=${sessList.status} names=${Array.isArray(sessList.data) ? sessList.data.map(s => `${s.name}:${s.hardware}`).join(",") : "?"}`);
      const existingCpu = Array.isArray(sessList.data) ? sessList.data.find(s => s.hardware === "cpu") : null;
      if (existingCpu) cpuName = existingCpu.name;
      else {
        await page.selectOption("#new-hardware", "cpu");
        await page.fill("#new-name", "cpu1");
        await page.click("#btn-new-session");
        await page.waitForFunction(n => Array.from(document.querySelectorAll("#session-select option"))
          .some(o => o.value === n), "cpu1", { timeout: 180000 });
        cpuName = "cpu1";
      }
      state.cpuName = cpuName;
      check("CPU session available in console", !!cpuName, `cpuName=${cpuName}`);

      await page.goto(`${BASE}/console`, { waitUntil: "networkidle" });
      await page.waitForSelector("#session-select");
      await page.waitForFunction(n => Array.from(document.querySelectorAll("#session-select option"))
        .some(o => o.value === n), cpuName, { timeout: 30000 });
      await page.selectOption("#session-select", cpuName);

      await page.fill(".cell textarea", 'print("browser-cpu-ok", 6*7)');
      await page.click(".cell .btn.primary");
      await page.waitForFunction(() => {
        const out = document.querySelector(".cell .cellout");
        const btn = document.querySelector(".cell .btn.primary");
        const num = document.querySelector(".cell .num");
        return out && out.textContent.includes("browser-cpu-ok 42") && btn && !btn.disabled &&
               num && num.textContent.trim() === "[1]";
      }, null, { timeout: 120000 });
      check("CPU exec runs code and renders output", (await page.textContent(".cell .cellout")).includes("browser-cpu-ok 42"),
            JSON.stringify(await page.textContent(".cell .cellout")));
      await shot("d04-console-cpu-exec");

      await page.click("#btn-keep-alive");
      await page.waitForFunction(() => {
        const t = document.getElementById("toast");
        return t && !t.classList.contains("hidden") && /Keep-alive|Ping failed/.test(t.textContent);
      }, null, { timeout: 30000 });
      const kaToast = (await page.textContent("#toast")).trim();
      await shot("d05-console-keepalive");
      check("keep-alive button reports success", /Keep-alive ping sent\./.test(kaToast), kaToast);

      await page.fill("#install-pkgs", "six");
      await page.click("#btn-install");
      await page.waitForFunction(() => {
        const b = document.getElementById("btn-install");
        const t = document.getElementById("toast");
        return b && !b.disabled && b.textContent === "Install" && t && /Packages installed|Install exited/.test(t.textContent);
      }, null, { timeout: 180000 });
      const instToast = (await page.textContent("#toast")).trim();
      await page.fill(".cell textarea", 'import six\nprint("six-version", six.__version__)');
      await page.click(".cell .btn.primary");
      await page.waitForFunction(() => {
        const out = document.querySelector(".cell .cellout");
        const btn = document.querySelector(".cell .btn.primary");
        return out && out.textContent.includes("six-version 1.") && btn && !btn.disabled;
      }, null, { timeout: 120000 });
      check("install six + import works in UI", /Packages installed\./.test(instToast) &&
            (await page.textContent(".cell .cellout")).includes("six-version 1."),
            `${instToast} | ${(await page.textContent(".cell .cellout")).trim()}`);
      await shot("d06-console-import-six");

      // Upload
      await page.setInputFiles("#file-input", uploadPath);
      const [upResp] = await Promise.all([
        page.waitForResponse(r => r.url().includes("/files/upload") && r.request().method() === "POST", { timeout: 60000 }),
        page.click("#btn-upload"),
      ]);
      const upStatus = upResp.status();
      await page.waitForFunction(() => {
        const t = document.getElementById("toast");
        return t && !t.classList.contains("hidden") && /Uploaded/.test(t.textContent);
      }, null, { timeout: 30000 });
      const upToast = (await page.textContent("#toast")).trim();
      await page.waitForFunction(() => Array.from(document.querySelectorAll("#file-list .rowitem"))
        .some(r => r.textContent.includes("upload-demo.bin")), null, { timeout: 20000 });
      check("file upload via UI works (1024 bytes, toast, list refresh)",
            upStatus === 200 && upToast === "Uploaded 1,024 bytes." &&
            Array.from(await page.locator("#file-list .rowitem").allTextContents()).some(t => t.includes("upload-demo.bin")),
            `status=${upStatus} toast="${upToast}"`);
      await shot("d07-console-file-uploaded");

      // Download
      const dlPath = path.join(TMP, "download-demo.bin");
      const row = page.locator("#file-list .rowitem").filter({ hasText: "upload-demo.bin" });
      const [download] = await Promise.all([
        page.waitForEvent("download", { timeout: 30000 }),
        row.getByRole("button", { name: "Download" }).click(),
      ]);
      await download.saveAs(dlPath);
      const dlBytes = fs.readFileSync(dlPath);
      check("file download via UI is byte-identical",
            download.suggestedFilename() === "upload-demo.bin" && dlBytes.equals(uploadBytes),
            `filename=${download.suggestedFilename()} bytes=${dlBytes.length} identical=${dlBytes.equals(uploadBytes)}`);
      await shot("d08-console-file-downloaded");

      // Delete
      const [delResp] = await Promise.all([
        page.waitForResponse(r => r.url().includes("/sessions/") && r.url().split("?")[0].endsWith("/files") &&
                                     r.request().method() === "DELETE", { timeout: 30000 }),
        row.getByRole("button", { name: "Delete" }).click(),
      ]);
      await page.waitForFunction(() => !Array.from(document.querySelectorAll("#file-list .rowitem"))
        .some(r => r.textContent.includes("upload-demo.bin")), null, { timeout: 20000 });
      check("file delete via UI works (confirm dialog + list refresh)",
            delResp.status() === 200 && dialogs.some(m => m.includes("Delete upload-demo.bin?")),
            `status=${delResp.status()}`);
      await shot("d09-console-file-deleted");

      // History (API returns {session,count,events})
      await page.click("#btn-history");
      await page.waitForFunction(() => {
        const o = document.getElementById("info-output");
        return o && o.textContent.includes('"events"') && o.textContent.length > 30;
      }, null, { timeout: 30000 });
      let hist = null;
      try { hist = JSON.parse(await page.textContent("#info-output")); } catch {}
      const evs = (hist && hist.events) || [];
      check("history button displays event journal",
            hist && hist.session === cpuName && evs.length > 0 &&
            evs.some(e => e.event_type === "execution"),
            `events=${evs.length} types=${[...new Set(evs.map(e => e.event_type))].join(",")}`);
      await shot("d10-console-history");

      // Export ipynb
      const [ipynbDl] = await Promise.all([
        page.waitForEvent("download", { timeout: 30000 }),
        page.click("#btn-export-ipynb"),
      ]);
      const ipynbPath = path.join(TMP, "export-live.ipynb");
      await ipynbDl.saveAs(ipynbPath);
      let nb = null;
      try { nb = JSON.parse(fs.readFileSync(ipynbPath, "utf8")); } catch {}
      check("export .ipynb downloads valid notebook JSON",
            ipynbDl.suggestedFilename().endsWith(".ipynb") && nb && Array.isArray(nb.cells) && nb.cells.length > 0,
            `filename=${ipynbDl.suggestedFilename()} cells=${nb && nb.cells && nb.cells.length}`);
      await shot("d11-console-export");

      await page.click("#btn-usage");
      await page.waitForFunction(() => {
        const o = document.getElementById("info-output");
        return o && o.textContent.trim().startsWith("{") && o.textContent.length > 10;
      }, null, { timeout: 30000 });
      let usage = null;
      try { usage = JSON.parse(await page.textContent("#info-output")); } catch {}
      check("usage button displays CCU info", !!usage && typeof usage === "object" && Object.keys(usage).length > 0,
            `keys=${Object.keys(usage || {}).join(",")}`);
      await shot("d12-console-usage");

      await page.fill(".cell textarea", 'raise ValueError("intentional-ui-test")');
      await page.click(".cell .btn.primary");
      await page.waitForFunction(() => {
        const out = document.querySelector(".cell .cellout");
        const btn = document.querySelector(".cell .btn.primary");
        return out && out.textContent.includes("ValueError") && btn && !btn.disabled;
      }, null, { timeout: 60000 });
      await shot("d13-console-error-output");
      const errOut = await page.textContent(".cell .cellout");
      check("exec error renders in cell without breaking UI", errOut.includes("intentional-ui-test"),
            JSON.stringify(errOut.slice(0, 140)));

      await page.fill(".cell textarea", 'stay = 123\nprint("set", stay)');
      await page.click(".cell .btn.primary");
      await page.waitForFunction(() => {
        const out = document.querySelector(".cell .cellout");
        const btn = document.querySelector(".cell .btn.primary");
        return out && out.textContent.includes("set 123") && btn && !btn.disabled;
      }, null, { timeout: 60000 });
      await page.click("#btn-restart-kernel");
      await page.waitForFunction(() => {
        const t = document.getElementById("toast");
        return t && !t.classList.contains("hidden") && /Kernel restarted/.test(t.textContent);
      }, null, { timeout: 30000 });
      await page.fill(".cell textarea", "print(stay)");
      await page.click(".cell .btn.primary");
      await page.waitForFunction(() => {
        const out = document.querySelector(".cell .cellout");
        const btn = document.querySelector(".cell .btn.primary");
        return out && out.textContent.includes("NameError") && btn && !btn.disabled;
      }, null, { timeout: 120000 });
      await shot("d14-console-kernel-restarted");
      check("restart kernel clears Python state", (await page.textContent(".cell .cellout")).includes("NameError"));

      // Drive-mount UI
      try {
        await page.click("#btn-drive-mount");
        await page.waitForFunction(() => {
          const t = document.getElementById("drive-mount-status")?.textContent || "";
          return /Google Drive access is needed|Google Drive is mounted|Mount failed/.test(t);
        }, null, { timeout: 120000 });
        const dmText = (await page.textContent("#drive-mount-status")).trim();
        const dmHref = await page.getAttribute("#drive-mount-status a", "href").catch(() => null);
        await shot("d15-console-drive-mount");
        check("drive-mount button renders server response",
              /Google Drive access is needed|Google Drive is mounted/.test(dmText),
              `${dmText} | link=${dmHref ? "present" : "none"}`);
      } catch (e) {
        await shot("d15-console-drive-mount-fail");
        check("drive-mount button renders server response", false, `error: ${e.message}`);
      }
    }

    // 3. GPU (T4) session
    let gpuName = null;
    {
      await page.goto(`${BASE}/console`, { waitUntil: "networkidle" });
      await page.waitForSelector("#session-select");
      await page.selectOption("#new-hardware", "t4");
      await page.fill("#new-name", "gpu1");
      const [gpuResp] = await Promise.all([
        page.waitForResponse(r => r.url() === `${BASE}/sessions` && r.request().method() === "POST", { timeout: 240000 }),
        page.click("#btn-new-session"),
      ]);
      const gb = await gpuResp.json().catch(() => ({}));
      gpuName = gb.name;
      state.gpuName = gpuName;
      check("create T4 GPU session via UI", gpuResp.status() === 200 && gpuName === "gpu1" && gb.hardware === "t4",
            `status=${gpuResp.status()} name=${gb.name} hardware=${gb.hardware}`);
      if (gpuResp.status() === 200 && gpuName) {
        await page.waitForFunction(n => Array.from(document.querySelectorAll("#session-select option"))
          .some(o => o.value === n), gpuName, { timeout: 30000 });
        await page.selectOption("#session-select", gpuName);
        await page.waitForTimeout(300);
        await shot("d16-console-gpu-created");
        await page.fill(".cell textarea",
          'import torch\nprint("cuda:", torch.cuda.is_available())\nprint("device:", torch.cuda.get_device_name(0) if torch.cuda.is_available() else "none")');
        await page.click(".cell .btn.primary");
        await page.waitForFunction(() => {
          const out = document.querySelector(".cell .cellout");
          const btn = document.querySelector(".cell .btn.primary");
          return out && /cuda:|Error|Traceback/.test(out.textContent) && btn && !btn.disabled;
        }, null, { timeout: 180000 });
        const gpuOut = (await page.textContent(".cell .cellout")).trim();
        await shot("d17-console-gpu-exec");
        check("T4 GPU session reports CUDA + Tesla T4",
              /cuda:\s*True/.test(gpuOut) && /Tesla T4/.test(gpuOut),
              JSON.stringify(gpuOut.slice(0, 200)));
      } else {
        check("T4 GPU session created (skipped exec)", false, `status=${gpuResp.status()}`);
      }
      const keyNow = await page.evaluate(() => localStorage.getItem("colab_key"));
      const after = await apiFromPage(page, "GET", "/sessions", { key: keyNow });
      check("both CPU and GPU sessions listed",
            after.status === 200 && after.data.some(s => s.name === cpuName) &&
            after.data.some(s => s.name === gpuName),
            `sessions=${Array.isArray(after.data) ? after.data.map(s => `${s.name}:${s.hardware}`).join(",") : "?"}`);
    }

    // 4. Explorer
    {
      await page.goto(`${BASE}/explorer`, { waitUntil: "networkidle" });
      await page.waitForSelector("#endpoint-list .rowitem");
      const count = await page.locator("#endpoint-list .rowitem").count();
      await shot("d18-explorer");
      check("explorer lists all endpoints", count >= 30, `count=${count}`);
      const pick = async (exactPath) => {
        const idx = await page.evaluate(p => Array.from(document.querySelectorAll("#endpoint-list .rowitem"))
          .findIndex(r => r.querySelector(".path")?.textContent === p), exactPath);
        if (idx < 0) throw new Error(`endpoint not found: ${exactPath}`);
        await page.locator("#endpoint-list .rowitem").nth(idx).click();
        await page.waitForSelector("#tryit:not(.hidden)");
      };
      const send = async () => {
        await page.click("#btn-tryit-send");
        await page.waitForFunction(() => {
          const o = document.getElementById("tryit-response");
          return o && o.textContent.startsWith("HTTP ");
        }, null, { timeout: 60000 });
        return page.textContent("#tryit-response");
      };
      await pick("/auth/whoami");
      const whoResp = await send();
      await shot("d19-explorer-whoami");
      check("explorer GET /auth/whoami try-it", whoResp.includes("HTTP 200") && whoResp.includes(EMAIL),
            whoResp.slice(0, 100).replace(/\n/g, " "));
      await pick("/usage");
      const usageResp = await send();
      await shot("d20-explorer-usage");
      check("explorer GET /usage try-it", usageResp.includes("HTTP 200"), usageResp.slice(0, 100).replace(/\n/g, " "));
      await pick("/health");
      const healthResp = await send();
      await shot("d21-explorer-health");
      check("explorer GET /health try-it", healthResp.includes("HTTP 200") && healthResp.includes('"status": "ok"'),
            healthResp.slice(0, 100).replace(/\n/g, " "));
      await pick("/sessions/{name}/exec");
      await page.fill('#tryit-params input[data-param="name"]', cpuName);
      await page.fill("#tryit-body", JSON.stringify({ code: 'print("explorer-cpu-ok")', timeout: 30 }, null, 2));
      const execResp = await send();
      await shot("d22-explorer-exec");
      check("explorer POST /sessions/{name}/exec try-it (path param + JSON body)",
            execResp.includes("HTTP 200") && execResp.includes("explorer-cpu-ok"),
            execResp.slice(0, 160).replace(/\n/g, " "));
    }

    // 5. Keys: create, test in browser + fresh context + mobile, delete ALL
    let uiKey = null;
    {
      await page.goto(`${BASE}/keys`, { waitUntil: "networkidle" });
      await page.waitForFunction(() => document.querySelectorAll("#key-list .rowitem").length >= 1, null, { timeout: 20000 });
      const beforeRows = await page.locator("#key-list .rowitem").allTextContents();
      await shot("d23-keys-list");
      check("keys page lists existing keys", beforeRows.length >= 1, `rows=${beforeRows.length}`);

      await page.fill("#key-label", "ui2-test-key");
      const [kResp] = await Promise.all([
        page.waitForResponse(r => r.url().endsWith("/account/keys") && r.request().method() === "POST", { timeout: 30000 }),
        page.click("#btn-create-key"),
      ]);
      const kb = await kResp.json().catch(() => ({}));
      uiKey = kb.api_key;
      await page.waitForSelector("#key-created:not(.hidden)");
      const shownVal = (await page.textContent("#key-created-value")).trim();
      await page.waitForFunction(n => document.querySelectorAll("#key-list .rowitem").length === n, beforeRows.length + 1, { timeout: 15000 });
      await shot("d24-keys-created", { mask: [page.locator("#key-created-value")] });
      check("create API key via UI (shown once, listed)",
            kResp.status() === 200 && uiKey && uiKey.startsWith("gca_") && kb.label === "ui2-test-key" &&
            shownVal === uiKey && (await page.locator("#key-list .rowitem").count()) === beforeRows.length + 1,
            `status=${kResp.status()} label=${kb.label} prefix=${(uiKey || "").slice(0, 10)}…`);

      const newWho = await apiFromPage(page, "GET", "/auth/whoami", { key: uiKey });
      const newUsage = await apiFromPage(page, "GET", "/usage", { key: uiKey });
      check("new API key authenticates (whoami + usage)",
            newWho.status === 200 && newWho.data.email === EMAIL && newWho.data.account === "password" &&
            newUsage.status === 200,
            `whoami=${newWho.status}/${newWho.data && newWho.data.account} usage=${newUsage.status}`);

      const c2 = await browser.newContext({ viewport: { width: 1280, height: 900 } });
      const p2 = await c2.newPage();
      await c2.addInitScript(([k, m]) => {
        localStorage.setItem("colab_key", k);
        localStorage.setItem("colab_meta", JSON.stringify(m));
      }, [uiKey, { account: "password", email: EMAIL }]);
      await p2.goto(`${BASE}/console`, { waitUntil: "networkidle" });
      await p2.waitForSelector("#session-select");
      await p2.waitForFunction(n => Array.from(document.querySelectorAll("#session-select option"))
        .some(o => o.value === n), cpuName, { timeout: 30000 });
      await p2.screenshot({ path: `${SHOT_DIR}/d25-console-second-browser-with-api-key.png`, fullPage: true });
      shots.push(`${SHOT_DIR}/d25-console-second-browser-with-api-key.png`);
      check("new API key alone works in a fresh browser context",
            (await p2.textContent("#tb-badge")).trim() === "account" &&
            (await p2.locator("#session-select option").allTextContents()).some(t => t.includes(cpuName)),
            `badge=${(await p2.textContent("#tb-badge")).trim()}`);
      await c2.close();

      const c3 = await browser.newContext({ viewport: { width: 390, height: 844 } });
      const p3 = await c3.newPage();
      const mobileProblems = [];
      p3.on("pageerror", (e) => mobileProblems.push(e.message));
      await c3.addInitScript(([k, m]) => {
        localStorage.setItem("colab_key", k);
        localStorage.setItem("colab_meta", JSON.stringify(m));
      }, [uiKey, { account: "password", email: EMAIL }]);
      for (const [name, url] of [["d26-mobile-console", "/console"], ["d27-mobile-keys", "/keys"],
                                   ["d28-mobile-explorer", "/explorer"], ["d29-mobile-account", "/account"]]) {
        await p3.goto(`${BASE}${url}`, { waitUntil: "networkidle" });
        await p3.waitForTimeout(900);
        const file = `${SHOT_DIR}/${name}.png`;
        await p3.screenshot({ path: file, fullPage: true });
        shots.push(file);
        const ov = await p3.evaluate(() => ({ scrollW: document.documentElement.scrollWidth, innerW: window.innerWidth }));
        check(`${name}: no horizontal overflow / page errors`,
              ov.scrollW <= ov.innerW + 2 && mobileProblems.length === 0,
              `scrollW=${ov.scrollW} innerW=${ov.innerW} errors=${mobileProblems.join("|")}`);
      }
      await c3.close();

      await page.goto(`${BASE}/keys`, { waitUntil: "networkidle" });
      await page.waitForFunction(() => document.querySelectorAll("#key-list .rowitem").length >= 1, null, { timeout: 15000 });
      const curKey = await page.evaluate(() => localStorage.getItem("colab_key"));
      let guard = 0;
      let signedOutByKeyDelete = false;
      let currentConfirm = "";
      while (guard++ < 12) {
        const rows = await page.evaluate(() => Array.from(document.querySelectorAll("#key-list .rowitem")).map((r, i) => ({
          i,
          prefix: (r.querySelector(".title")?.textContent || "").replace("…", "").trim(),
          meta: (r.querySelector(".meta")?.textContent || "").split(" · ")[0],
        })));
        if (!rows.length) break;
        const curRow = rows.find(r => curKey.startsWith(r.prefix));
        const target = rows.find(r => !curKey.startsWith(r.prefix)) || curRow;
        const isCurrent = curKey.startsWith(target.prefix);
        const dialogIdx = dialogs.length;
        let dStatus = 0;
        for (let attempt = 1; attempt <= 4; attempt++) {
          const [dResp] = await Promise.all([
            page.waitForResponse(r => /\/account\/keys\/\d+$/.test(r.url()) && r.request().method() === "DELETE", { timeout: 30000 }),
            page.locator("#key-list .rowitem").nth(target.i).getByRole("button", { name: "Delete" }).click(),
          ]);
          dStatus = dResp.status();
          if (dStatus === 200) break;
          await page.waitForTimeout(1000 * attempt);
        }
        state.keysDeleted++;
        if (isCurrent && dialogs[dialogIdx]) currentConfirm = dialogs[dialogIdx];
        check(`delete key ${target.prefix}… (${target.meta}) via UI`, dStatus === 200,
              `status=${dStatus} isCurrent=${isCurrent}`);
        if (dStatus !== 200) break;
        if (isCurrent) {
          signedOutByKeyDelete = true;
          await page.waitForURL(u => u.pathname === "/" || u.pathname === "/index", { timeout: 15000 }).catch(() => {});
          await page.waitForTimeout(500);
          break;
        }
        await page.waitForFunction(n => document.querySelectorAll("#key-list .rowitem").length === n,
                                   rows.length - 1, { timeout: 15000 }).catch(() => {});
      }
      await shot("d30-keys-all-deleted-signed-out");
      check("current-key delete dialog warns sign-out", /signed in with it/.test(currentConfirm), currentConfirm);
      const afterDelAll = await page.evaluate(() => ({
        key: localStorage.getItem("colab_key"),
        toast: document.getElementById("toast")?.textContent || "",
      }));
      check("deleting the current UI key signs the browser out cleanly",
            signedOutByKeyDelete && afterDelAll.key === null &&
            /Your session ended\. Sign in again\./.test(afterDelAll.toast),
            JSON.stringify(afterDelAll));
      const acctRows = await d1("SELECT user_id FROM accounts WHERE email = ?", [EMAIL]);
      state.uid = acctRows[0] && acctRows[0].user_id;
      const cnt = await d1("SELECT COUNT(*) AS n FROM api_keys WHERE user_id = ?", [state.uid]);
      check("all API keys deleted (D1 api_keys count = 0)", Number(cnt[0].n) === 0,
            `count=${cnt[0].n} keysDeleted=${state.keysDeleted}`);
      const oldKeyCheck = await apiFromPage(page, "GET", "/auth/whoami", { key: uiKey });
      check("deleted API key rejected (401)", oldKeyCheck.status === 401, `status=${oldKeyCheck.status}`);
    }

    // 6. Re-login, account page copy, wrong delete password inline, then real deletion
    {
      await page.goto(`${BASE}/`, { waitUntil: "networkidle" });
      await page.fill("#login-email", EMAIL);
      await page.fill("#login-password", PASSWORD);
      await page.click("#btn-login");
      await page.waitForURL(u => u.pathname === "/console", { timeout: 60000 });
      await page.waitForSelector("#session-select");
      await page.waitForTimeout(800);
      await shot("d31-relogin-after-delete-all-keys");
      const keyAfterLogin = await page.evaluate(() => localStorage.getItem("colab_key"));
      const keysNow = await apiFromPage(page, "GET", "/account/keys", { key: keyAfterLogin });
      check("relogin after deleting all keys works and issues a fresh key",
            keysNow.status === 200 && Array.isArray(keysNow.data) && keysNow.data.length === 1 && keysNow.data[0].label === "login",
            `keys=${Array.isArray(keysNow.data) ? keysNow.data.map(k => k.label).join(",") : "?"}`);
      const sessionsBefore = await apiFromPage(page, "GET", "/sessions", { key: keyAfterLogin });
      const liveNames = Array.isArray(sessionsBefore.data) ? sessionsBefore.data.map(s => s.name) : [];
      check("CPU + GPU sessions still alive before account deletion",
            sessionsBefore.status === 200 && liveNames.includes(state.cpuName) && liveNames.includes(state.gpuName),
            `sessions=${liveNames.join(",")}`);

      await page.goto(`${BASE}/account`, { waitUntil: "networkidle" });
      await page.waitForSelector("#account-card:not(.hidden)");
      await shot("d32-account-page");
      const acctTypeText = ((await page.textContent("#account-card .rowitem:nth-child(2) .meta")) || "").replace(/\s+/g, " ").trim();
      state.accountCopy = acctTypeText;
      check("account type copy no longer claims encrypted-at-rest by Google",
            !/encrypted-at-rest/i.test(acctTypeText) && /server-side/i.test(acctTypeText), acctTypeText);

      const keyBefore = await page.evaluate(() => localStorage.getItem("colab_key"));
      await page.fill("#del-password", "WrongPass!123");
      await page.click("#btn-delete-account");
      await page.waitForSelector("#delete-error:not(.hidden)", { timeout: 30000 });
      const wrongDel = await page.evaluate(() => ({
        path: location.pathname,
        key: localStorage.getItem("colab_key"),
        errVisible: !document.getElementById("delete-error").classList.contains("hidden"),
        errText: document.getElementById("delete-error").textContent.trim(),
      }));
      await shot("d33-account-wrong-password-inline");
      check("wrong delete password shows inline error and keeps session",
            /Invalid email or password/.test(wrongDel.errText) && wrongDel.errVisible &&
            wrongDel.key === keyBefore && wrongDel.path === "/account",
            `path=${wrongDel.path} text="${wrongDel.errText}" stillSignedIn=${wrongDel.key === keyBefore}`);

      await page.fill("#del-password", PASSWORD);
      const dialogIdx = dialogs.length;
      const [delResp] = await Promise.all([
        page.waitForResponse(r => r.url().endsWith("/account/delete") && r.request().method() === "POST", { timeout: 240000 }),
        page.click("#btn-delete-account"),
      ]);
      const delStatus = delResp.status();
      let delBody = {};
      for (let i = 0; i < 50 && !delBody.deleted; i++) {
        const raw = await page.evaluate(() => sessionStorage.getItem("__delResult")).catch(() => null);
        if (raw) {
          try { delBody = JSON.parse(JSON.parse(raw).body); } catch {}
          if (delBody.deleted !== undefined) break;
        }
        await page.waitForTimeout(100);
      }
      state.sessionsReleased = delBody.sessions_released;
      check("browser DELETE account succeeds and releases all live VMs",
            delStatus === 200 && delBody.deleted === true && delBody.sessions_released >= 2,
            `status=${delStatus} body=${JSON.stringify(delBody)}`);
      check("delete confirm dialog shown", /deletes your account/.test(dialogs[dialogIdx] || ""),
            dialogs[dialogIdx] || "");
      await page.waitForURL(u => u.pathname === "/" || u.pathname === "/index", { timeout: 20000 });
      await page.waitForTimeout(500);
      const afterDelete = await page.evaluate(() => ({
        key: localStorage.getItem("colab_key"),
        meta: localStorage.getItem("colab_meta"),
      }));
      await shot("d34-index-after-account-delete");
      check("browser cleared session after account deletion", afterDelete.key === null && afterDelete.meta === null,
            JSON.stringify(afterDelete));

      for (const [label, k] of [["login key", keyAfterLogin], ["ui2 test key", uiKey]]) {
        const r = await apiFromPage(page, "GET", "/auth/whoami", { key: k });
        check(`${label} rejected after account deletion`, r.status === 401, `status=${r.status}`);
      }
      const loginTry = await page.evaluate(async ({ email, password }) => {
        const prep = await (await fetch("/auth/login/prep", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email }),
        })).json();
        const encoder = new TextEncoder();
        const keyMaterial = await crypto.subtle.importKey("raw", encoder.encode(password), "PBKDF2", false, ["deriveBits"]);
        const salt = Uint8Array.from(atob(prep.salt.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));
        const bits = await crypto.subtle.deriveBits({ name: "PBKDF2", salt, iterations: prep.iterations || 600000, hash: "SHA-256" }, keyMaterial, 256);
        const derived = btoa(String.fromCharCode(...new Uint8Array(bits))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
        const r = await fetch("/auth/login", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ email, derived }),
        });
        return r.status;
      }, { email: EMAIL, password: PASSWORD });
      check("password login fails after account deletion", loginTry === 401, `status=${loginTry}`);

      const d1Acct = await d1("SELECT COUNT(*) AS n FROM accounts WHERE email = ?", [EMAIL]);
      const d1Cred = await d1("SELECT COUNT(*) AS n FROM google_creds WHERE user_id = ?", [state.uid]);
      const d1Key = await d1("SELECT COUNT(*) AS n FROM api_keys WHERE user_id = ?", [state.uid]);
      check("D1 account erased (account, creds, keys = 0)",
            Number(d1Acct[0].n) === 0 && Number(d1Cred[0].n) === 0 && Number(d1Key[0].n) === 0,
            `accounts=${d1Acct[0].n} creds=${d1Cred[0].n} keys=${d1Key[0].n}`);
      const gone = await pollUntil(async () => (await kvList(`user:${state.uid}:`)).length === 0, 25000);
      check("KV user:* keys purged after account deletion", gone,
            `leftover=${(await kvList(`user:${state.uid}:`)).length}`);
      await shot("d35-final-signed-out");
      save("run2-complete");
    }
  } catch (e) {
    fatal = e.message + "\n" + (e.stack || "").split("\n").slice(0, 4).join("\n");
    check("run2 completed without fatal exception", false, e.message);
    try { await shot("zz-run2-fatal"); } catch {}
  } finally {
    save(fatal ? "run2-fatal" : (failures ? "run2-failures" : "run2-all-pass"));
    console.log(`\nRESULT failures=${failures}/${checks.length} fatal=${!!fatal}`);
    if (fatal) console.log("FATAL:", fatal);
    console.log("PROBLEMS:", JSON.stringify(problems));
    await browser.close();
    process.exit(fatal ? 1 : (failures ? 2 : 0));
  }
})().catch(e => { console.error("PHASE_C2_FATAL:", e.message); process.exit(1); });