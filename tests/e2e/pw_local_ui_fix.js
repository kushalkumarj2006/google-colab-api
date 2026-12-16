/* Local UI verification for console.js fixes:
 * - ANSI SGR rendering (no raw escape codes)
 * - loadFiles() race guard (no duplicate/blank file list)
 */

const { chromium } = require("playwright");
const fs = require("fs");

(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await ctx.newPage();
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  await ctx.addInitScript(() => {
    localStorage.setItem("colab_key", "gca_demoKeyForLocalUI");
    localStorage.setItem("colab_meta", JSON.stringify({ account: "password", email: "demo@example.com" }));
  });
  await page.goto("http://127.0.0.1:8899/console.html", { waitUntil: "networkidle" });
  await page.waitForFunction(() => document.querySelectorAll("#file-list .rowitem").length === 3, null, { timeout: 10000 });

  // Rapid session switching while files requests are in flight -> must not duplicate
  for (let i = 0; i < 6; i++) {
    await page.selectOption("#session-select", i % 2 ? "analysis" : "gpu-job", { timeout: 5000 }).catch(() => {});
  }
  await page.waitForTimeout(1200);
  const rows = await page.locator("#file-list .rowitem").count();
  console.log((rows === 3 ? "PASS" : "FAIL") + " file list not duplicated after rapid session changes — rows=" + rows);

  await page.selectOption("#session-select", "analysis");
  await page.waitForTimeout(500);
  await page.fill(".cell textarea", 'raise ValueError("intentional-ui-test")');
  await page.click(".cell .btn.primary");
  await page.waitForFunction(() => {
    const out = document.querySelector(".cell .cellout");
    const num = document.querySelector(".cell .num");
    return out && out.textContent.includes("intentional-ui-test") && num && /exit 1/.test(num.textContent);
  }, null, { timeout: 10000 });
  const info = await page.evaluate(() => {
    const out = document.querySelector(".cell .cellout");
    const colored = Array.from(out.querySelectorAll("span")).filter((s) => s.style.color).length;
    return { text: out.textContent, html: out.innerHTML.slice(0, 400), colored };
  });
  const noRaw = !info.text.includes("[0;31m") && !info.text.includes("\x1b");
  console.log((noRaw && info.colored > 0 ? "PASS" : "FAIL") + " ANSI rendered as colored text (no raw escapes) — coloredSpans=" + info.colored + " noRaw=" + noRaw);
  console.log("pageerrors:", JSON.stringify(errs));
  fs.mkdirSync("/tmp/opencode/local-ui", { recursive: true });
  await page.screenshot({ path: "/tmp/opencode/local-ui/ansi-console.png", fullPage: true });
  await browser.close();
  process.exit(noRaw && info.colored > 0 && rows === 3 && errs.length === 0 ? 0 : 1);
})().catch((e) => { console.error(e); process.exit(1); });