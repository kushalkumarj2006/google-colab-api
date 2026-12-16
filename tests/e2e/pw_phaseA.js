/* OAuth sign-in harness — Phase A
 * Drive the real Google OAuth flow in Chromium:
 * 1. POST /auth/url → get auth_url + state
 * 2. Open auth_url in browser, user signs in, copies code from SDK page
 * 3. Paste code into page form → POST /auth/token → site-token or API key
 * 4. Persist browser state (localStorage) for Phase B
 *
 * Usage:
 *   export CF_ACCOUNT_ID=... CF_API_TOKEN=...
 *   cd /tmp/opencode/pw
 *   PLAYWRIGHT_BROWSERS_PATH=/tmp/pw-browsers NODE_PATH=/tmp/opencode/pw/node_modules node pw_phaseA.js
 */

const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");

const BASE = "https://google-colab-api.ntwk.workers.dev";
const STATE_FILE = "/tmp/opencode/pw_state.json";
const CF_ACCT = process.env.CF_ACCOUNT_ID;
const CF_TOKEN = process.env.CF_API_TOKEN;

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

(async () => {
  const browser = await chromium.launch({ headless: false });
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();

  // 1. Get auth URL from API
  const authResp = await fetch(`${BASE}/auth/url`, { method: "POST" });
  const { auth_url, state } = await authResp.json();
  console.log("AUTH_URL:", auth_url);
  console.log("STATE:", state);
  console.log("\n→ Open this URL in the browser, sign in with Google, copy the authorization code from the SDK page.");
  console.log("→ Paste the code below when prompted.\n");

  // 2. Navigate to consent page
  await page.goto(auth_url, { waitUntil: "networkidle" });
  console.log("Waiting for you to complete Google sign-in and copy the code...");

  // 3. Wait for user to paste code (manual step - we'll use a simple prompt via console)
  const readline = require("readline").createInterface({ input: process.stdin, output: process.stdout });
  const code = await new Promise(resolve => readline.question("Paste authorization code here: ", resolve));
  readline.close();

  // 4. Exchange code for token
  const tokenResp = await fetch(`${BASE}/auth/token`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code, state })
  });
  const tokenData = await tokenResp.json();
  console.log("TOKEN RESPONSE:", JSON.stringify(tokenData, null, 2));

  // 5. Save browser state for Phase B
  if (tokenData.site_token) {
    // Site-only: inject localStorage
    await context.addInitScript(([token, meta]) => {
      localStorage.setItem("colab_key", token);
      localStorage.setItem("colab_meta", JSON.stringify(meta));
    }, [tokenData.site_token, { account: "site-only", email: tokenData.email, expires_at: tokenData.expires_at }]);
  } else if (tokenData.api_key) {
    // Permanent account
    await context.addInitScript(([token, meta]) => {
      localStorage.setItem("colab_key", token);
      localStorage.setItem("colab_meta", JSON.stringify(meta));
    }, [tokenData.api_key, { account: "password", email: tokenData.email }]);
  }

  // 6. Persist state
  const storage = await context.storageState();
  fs.writeFileSync(STATE_FILE, JSON.stringify(storage, null, 2));
  console.log(`\n✓ Browser state saved to ${STATE_FILE}`);

  await browser.close();
})().catch(e => { console.error("PHASE_A_FATAL:", e); process.exit(1); });