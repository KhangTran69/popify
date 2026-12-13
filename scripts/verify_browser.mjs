// Real Chromium verification against the isolated, synthetic preview.
import assert from "node:assert/strict";
import { checkReflow } from "./verify_reflow.mjs";
import { checkTextSpacing } from "./verify_text_spacing.mjs";
import { checkFocusNotObscured, checkShortSidebar } from "./verify_focus.mjs";
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { writeFileSync } from "node:fs";
import { setTimeout as pause } from "node:timers/promises";
const root = process.env.POPIFY_BROWSER_MODULES;
if (!root) throw Error("Set POPIFY_BROWSER_MODULES to the isolated npm installation directory");
const require = createRequire(resolve(root, "package.json"));
const { chromium } = require("playwright");
const axePath = require.resolve("axe-core/axe.min.js");
const base = "http://127.0.0.1:8002";
const child = spawn(process.env.PYTHON || "python", ["-m", "scripts.preview", "--port", "8002"], {
  stdio: ["ignore", "inherit", "inherit"], env: { ...process.env, POPIFY_ENV: "production", COOKIE_SECURE: "false" }
});
const report = [];
let browser;
async function scan(page, name) {
  await page.addScriptTag({ path: axePath });
  const result = await page.evaluate(async () => window.axe.run({
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] }
  }));
  const violations = result.violations.map(v => ({
    id: v.id, impact: v.impact, description: v.description, targets: v.nodes.map(n => n.target)
  }));
  report.push({ name, viewport: page.viewportSize(), violations });
  console.log("AXE " + JSON.stringify({page:name,violations:violations.map(v=>({rule:v.id,impact:v.impact,count:v.targets.length}))}));
  assert.deepEqual(violations, [], name + ": all detected WCAG A/AA violations");
  assert.equal(await page.locator("main").count(), 1, name + ": one main landmark");
}
try {
  let ready = false;
  for (let i = 0; i < 60; i++) {
    if (child.exitCode !== null) throw Error("Preview exited");
    try { ready = (await fetch(base + "/live")).ok; } catch {}
    if (ready) break;
    await pause(500);
  }
  assert(ready, "Preview did not become ready");
  browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  await page.goto(base + "/login");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(() => document.activeElement.textContent.trim()), "Skip to content");
  await checkFocusNotObscured(page, "login-skip-link", report);
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement.id), "main");
  await scan(page, "login");
  await checkReflow(page, "login", report, scan);
  await checkTextSpacing(page, "login", report);
  await page.setViewportSize({ width: 390, height: 844 });
  assert(await page.getByRole("heading", { level: 1, name: "Welcome back" }).isVisible());
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.getByLabel("Username").fill("preview");
  await page.getByLabel("Password").fill("preview-only");
  await Promise.all([page.waitForURL(base + "/"), page.getByRole("button", { name: "Sign in to workspace" }).click()]);
  await scan(page, "dashboard");
  await checkReflow(page, "dashboard", report, scan);
  await checkTextSpacing(page, "dashboard", report);
  await checkShortSidebar(page, "preview-short-sidebar", report);
  // Exercise the real guided run and native refresh checkbox in the synthetic preview.
  const csrf = await page.locator('form[action="/logout"] input[name="csrf_token"]').inputValue();
  const started = await page.request.post(base + "/demo/start", {
    form: { csrf_token: csrf }, maxRedirects: 0
  });
  assert.equal(started.status(), 303);
  const guidedUrl = new URL(started.headers().location, base).href;
  await page.goto(guidedUrl);
  const toggle = page.getByRole("checkbox", { name: "Automatically refresh while no control has focus" });
  await toggle.waitFor({ state: "visible" });
  assert.equal(await toggle.isChecked(), false);
  let reloads = 0;
  const countReload = frame => { if (frame === page.mainFrame()) reloads++; };
  page.on("framenavigated", countReload);
  await pause(5500);
  assert.equal(reloads, 0, "Manual refresh should not interrupt reading");
  await toggle.focus();
  await page.keyboard.press("Space");
  assert.equal(await toggle.isChecked(), true);
  await toggle.evaluate(el => el.blur());
  await page.waitForNavigation({ timeout: 15000 });
  await toggle.waitFor({ state: "visible" });
  assert.equal(await toggle.isChecked(), true);
  await toggle.focus();
  await page.keyboard.press("Space");
  assert.equal(await toggle.isChecked(), false);
  await Promise.all([
    page.waitForNavigation(),
    page.getByRole("link", { name: "Refresh status" }).click()
  ]);
  await toggle.waitFor({ state: "visible" });
  assert.equal(await toggle.isChecked(), false);
  page.off("framenavigated", countReload);
  await scan(page, "manual-refresh-guided-run");
  await page.setViewportSize({ width: 390, height: 844 });
  await scan(page, "mobile-manual-refresh-guided-run");
  await page.setViewportSize({ width: 1280, height: 900 });
  // Exercise the previously omitted queue and record templates with saved synthetic rows.
  for (const route of ["/queues/orders", "/queues/cases", "/queues/deliveries"]) {
    await page.goto(base + route);
    await page.locator("table tbody a.record-link").first().click();
    await scan(page, route + "-detail");
    await checkReflow(page, route + "-detail", report, scan);
  }
  assert.equal((await page.goto(base + "/missing-synthetic-route")).status(), 404);
  const missingHeading = page.getByRole("heading", {level:1});
  assert(await missingHeading.evaluate(el => document.activeElement === el));
  await scan(page, "unknown-route");
  await checkReflow(page, "unknown-route", report, scan);
  await page.goto(base + "/support");
  // Submit an oversized synthetic form using ordinary browser navigation.
  await Promise.all([page.waitForNavigation(), page.evaluate(() => {
    const form = document.createElement("form");
    form.method = "post";
    form.action = "/support";
    const field = document.createElement("input");
    field.type = "hidden";
    field.name = "message";
    field.value = "synthetic-admission-test".repeat(8000);
    form.append(field);
    document.body.append(form);
    form.submit();
  })]);
  const admissionHeading = page.getByRole("heading", {name:"Request not accepted"});
  assert(await admissionHeading.evaluate(el => document.activeElement === el));
  assert(!(await page.locator("main").innerText()).includes("synthetic-admission-test"));
  await scan(page, "admission-rejection");
  await checkReflow(page, "admission-rejection", report, scan);
  for (const route of ["/recovery", "/operations", "/queues/orders", "/queues/cases", "/queues/approvals", "/queues/deliveries", "/queues/failures", "/support", "/demo"]) {
    await page.goto(base + route);
    await scan(page, route);
    await checkReflow(page, route, report, scan);
    if (["/support", "/recovery", "/operations"].includes(route)) {
      await checkTextSpacing(page, route, report);
    }
  }
  await Promise.all([page.waitForURL(/\/demo\/scenarios\/\d+/), page.getByRole("button", { name: "Start success run" }).click()]);
  const scenario = page.url();
  await scan(page, "pending-scenario");
  await Promise.all([
    page.waitForURL(/\/approvals\/\d+(?:\?|$)/, { waitUntil: "load" }),
    page.getByRole("link", { name: "Review pending decision" }).click()
  ]);
  // Measure the rendered destination, after its stylesheet resources load.
  // A navigation commit alone can expose transient unstyled anchor geometry.
  await page.waitForLoadState("load");
  const toolbar = page.locator(".top-actions>.button");
  assert(await toolbar.count() > 0, "Expected approval toolbar controls");
  const targets = await toolbar.evaluateAll(links => links.map(link => {
    const rect = link.getBoundingClientRect();
    const style = getComputedStyle(link);
    return { width: rect.width, height: rect.height, minWidth: style.minWidth,
      minHeight: style.minHeight, display: style.display };
  }));
  report.push({ name: "approval-toolbar-targets", viewport: page.viewportSize(), targets });
  assert(targets.every(target => target.width >= 24 && target.height >= 24),
    "Approval toolbar targets must retain the WCAG minimum size: " + JSON.stringify(targets));
  await scan(page, "approval");
  await checkReflow(page, "approval", report, scan);
  await checkTextSpacing(page, "approval", report);
  await page.getByRole("link", { name: "Decision and recovery" }).click();
  assert.equal(await page.evaluate(() => document.activeElement.id), "approval-actions");
  await Promise.all([page.waitForURL(scenario), page.getByRole("button", { name: "Approve mock action" }).click()]);
  assert(await page.getByText(/mock action completed|mock execution completed|successfully completed|persisted mock|scenario complete/i).count() > 0,
         "Expected completed mock outcome in scenario");
  await page.setViewportSize({ width: 390, height: 844 });
  await scan(page, "mobile-scenario");
  await page.goto(base + "/recovery");
  await scan(page, "mobile-recovery");
  assert.equal(await page.locator('nav[aria-label="Recovery categories"] [aria-current="page"]').count(), 1);
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2),
         "Recovery page has horizontal overflow at mobile width");
  await page.goto(base + "/operations");
  await scan(page, "mobile-operations");
  const queue = page.getByRole("region", { name: "Queue health" });
  await queue.focus();
  assert(await queue.evaluate(el => document.activeElement === el));
  await checkFocusNotObscured(page, "mobile-queue-keyboard-focus", report);
  assert(await queue.evaluate(el => el.scrollWidth > el.clientWidth), "Expected scrollable mobile queue table");
  await page.keyboard.press("ArrowRight");
  await page.waitForFunction(() => document.activeElement.scrollLeft > 0);
  // A deliberately incomplete reconciliation must preserve valid input without
  // recording an assertion. Exercise actual HTML form correction and keyboard focus.
  await page.goto(base + "/demo");
  await Promise.all([
    page.waitForURL(/\/demo\/scenarios\/\d+/),
    page.getByRole("button", {name:"Start recovery run"}).click()
  ]);
  await page.getByRole("link", {name:"Review pending decision"}).click();
  const ambiguousApproval = page.url();
  await page.getByRole("button", {name:"Approve mock action"}).click();
  await page.goto(ambiguousApproval);
  await page.getByLabel("New operator conclusion").selectOption("confirmed_not_executed");
  const explanation = "Synthetic browser evidence requires a supporting reference.";
  await page.getByLabel("Evidence and explanation").fill(explanation);
  await Promise.all([page.waitForNavigation(), page.getByRole("button", {name:"Append reconciliation"}).click()]);
  const correction = page.getByRole("heading", {name:"Check your reconciliation"});
  assert(await correction.evaluate(el => document.activeElement === el));
  assert.equal(await page.getByLabel("Evidence and explanation").inputValue(), explanation);
  await page.getByRole("link", {name:/Supporting reference: A supporting reference/}).focus();
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(() => document.activeElement.id), "reconcile-reference");
  await checkFocusNotObscured(page, "reconciliation-correction-focus", report);
  await checkReflow(page, "reconciliation-correction", report, scan);
  await checkTextSpacing(page, "reconciliation-correction", report);
  console.log("PASS: Chromium keyboard navigation, login, representative pages, mock approval and mobile recovery");
} finally {
  writeFileSync(process.env.POPIFY_ACCESSIBILITY_REPORT || "accessibility-report.json", JSON.stringify(report, null, 2));
  if (browser) await browser.close();
  child.kill("SIGTERM");
}
