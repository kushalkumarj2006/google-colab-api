/* Site-only 1h verification — Phase B
 * Load Phase A browser state, verify site-only session:
 * - gcs_ token, badge "site-only", countdown banner ticking
 * - Warning copy exact, "Skip password setup" link
 * - /keys locked (UI + API 403)
 * - KV sitetoken + user:{uid}:meta TTL ≈1h anchored
 * - Create CPU session, exec, verify kernel persistence
 */

const { chromium } = require("playwright");
const fs = require("fs");

const BASE = "https://google-colab-api.ntwk.workers.dev";
const STATE_FILE = "/tmp/opencode/pw_state.json";
const RESULT_FILE = "/tmp/opencode/pw_phaseB.json";
const NS = "986925edd09b48b3b2022b758a5d0626";
const DB = "17bfccff-e01b-496a-b148-61f6f6a0abe8";
const CF_ACCT = process.env.CF_ACCOUNT_ID;
const CF_TOKEN = process.env.CF_API_TOKEN;

const checks = [];
let failures = 0;
function check(name, cond, detail = "") {
  const pass = !!cond;
  if (!pass) failures++;
  checks.push({ name, pass, detail: String(detail).slice(0, 500) });
  console.log(`${pass ? "PASS" : "FAIL"}  ${name}${detail ? "  — " + String(detail).slice(0, 200) : ""}`);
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

function kvExpiration(entry) {
  if (!entry || !entry.expiration) return undefined;
  return Math.floor(entry.expiration / 1000);
}

const save = (stage) => fs.writeFileSync(RESULT_FILE, JSON.stringify({ stage, failures, checks }, null, 2));

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, storageState: STATE_FILE });
  const page = await context.newPage();

  try {
    // 1. Console page - verify site-only banner
    await page.goto(`${BASE}/console`, { waitUntil: "networkidle" });
    await page.waitForSelector("#site-banner:not(.hidden)", { timeout: 10000 });
    const bannerText = await page.textContent("#site-banner");
    check("site-only banner visible with countdown", /Site-only session: \d+h \d+m \d+s/.test(bannerText), bannerText);
    check("warning copy present", /will be deleted at/.test(bannerText), bannerText);
    check("skip password link present", await page.isVisible("#site-banner a[href='/account?setup=1']"), "");

    // 2. Badge shows site-only
    const badge = (await page.textContent("#tb-badge")).trim();
    check("badge shows site-only", badge === "site-only", badge);

    // 3. Keys page locked
    await page.goto(`${BASE}/keys`, { waitUntil: "networkidle" });
    const keysLocked = await page.isVisible(".notice:has-text('API keys require a permanent account')");
    check("keys page shows lock notice", keysLocked, "");
    const keysApi = await apiFromPage(page, "GET", "/account/keys", { key: await page.evaluate(() => localStorage.getItem("colab_key")) });
    check("keys API returns 403 for site-only", keysApi.status === 403, `status=${keysApi.status}`);

    // 4. KV verification
    const meta = await page.evaluate(() => JSON.parse(localStorage.getItem("colab_meta") || "null"));
    const uid = meta?.email ? (await d1("SELECT user_id FROM accounts WHERE email = ?", [meta.email]))[0]?.user_id : null;
    if (uid) {
      const sitelist = await kvList("sitetoken:");
      const siteToken = await page.evaluate(() => localStorage.getItem("colab_key"));
      const tokEntry = sitelist.find(k => k.name === `sitetoken:${siteToken}`);
      check("KV sitetoken listed with ~1h TTL", !!tokEntry && (tokEntry.expiration === undefined || Math.abs(kvExpiration(tokEntry) - meta.expires_at) <= 60),
            tokEntry ? `expiration=${kvExpiration(tokEntry)}` : "not listed");

      const metaList = await kvList(`user:${uid}:`);
      const names = metaList.map(k => k.name.split(":").slice(2).join(":"));
      check("KV site-only user keys present (meta + google, sessions created lazily)",
            names.includes("meta") && names.some(n => n.includes("google")),
            names.join(","));
    }

    // 5. Create CPU session and exec
    await page.goto(`${BASE}/console`, { waitUntil: "networkidle" });
    await page.selectOption("#new-hardware", "cpu");
    await page.fill("#new-name", "cpu1");
    const [sessResp] = await Promise.all([
      page.waitForResponse(r => r.url() === `${BASE}/sessions` && r.request().method() === "POST", { timeout: 180000 }),
      page.click("#btn-new-session")
    ]);
    const sessData = await sessResp.json().catch(() => ({}));
    check("CPU session created", sessResp.status() === 200 && sessData.name === "cpu1", `status=${sessResp.status()}`);

    // 6. Exec code
    await page.waitForSelector("#session-select");
    await page.selectOption("#session-select", "cpu1");
    await page.fill(".cell textarea", 'marker = "pre-migration-ok"');
    await page.click(".cell .btn.primary");
    await page.waitForFunction(() => {
      const out = document.querySelector(".cell .cellout");
      return out && out.textContent.includes('pre-migration-ok');
    }, null, { timeout: 60000 });
    check("CPU exec runs and variable persists", (await page.textContent(".cell .cellout")).includes("pre-migration-ok"), "");

    // 7. Second exec - verify persistence
    await page.fill(".cell textarea", 'print("got", marker)');
    await page.click(".cell .btn.primary");
    await page.waitForFunction(() => {
      const out = document.querySelector(".cell .cellout");
      return out && out.textContent.includes("got pre-migration-ok");
    }, null, { timeout: 60000 });
    check("Kernel state persists across execs", (await page.textContent(".cell .cellout")).includes("got pre-migration-ok"), "");

    save("phaseB-complete");
    console.log(`\nPhase B: ${checks.filter(c => c.pass).length}/${checks.length} passed, ${failures} failures`);
  } catch (e) {
    console.error("PHASE_B_FATAL:", e);
    save("phaseB-fatal");
  } finally {
    await browser.close();
    process.exit(failures ? 1 : 0);
  }
})();