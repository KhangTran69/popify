// Actual private staging browser role checks. CI-only test certificate is verified
// by verify_staging.py. Keep CSP enabled for all application interactions.
import assert from "node:assert/strict";
import { checkReflow } from "./verify_reflow.mjs";
import { checkTextSpacing } from "./verify_text_spacing.mjs";
import { checkFocusNotObscured, checkShortSidebar } from "./verify_focus.mjs";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { writeFileSync, readFileSync } from "node:fs";
import { setTimeout as pause } from "node:timers/promises";
const root = process.env.POPIFY_BROWSER_MODULES;
if (!root) throw Error("Set isolated browser modules directory");
const require = createRequire(resolve(root, "package.json"));
const { chromium } = require("playwright");
const axeSource = readFileSync(require.resolve("axe-core/axe.min.js"),"utf8");
const base = "https://localhost:8444";
const report = [];
const browser = await chromium.launch({headless:true});
async function signIn(role) {
  const context = await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:1280,height:900}});
  const page = await context.newPage();
  await page.goto(base + "/login");
  await page.keyboard.press("Tab");
  assert.equal(await page.evaluate(()=>document.activeElement.textContent.trim()),"Skip to content");
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(()=>document.activeElement.id),"main");
  await page.getByLabel("Username").fill("ci-staging-" + role);
  await page.getByLabel("Password").fill("synthetic-staging-test-password");
  await Promise.all([page.waitForURL(base + "/"), page.getByRole("button",{name:"Sign in to workspace"}).click()]);
  return {page,context};
}
async function scan(page,name) {
  // DevTools evaluation instruments the page without relaxing its CSP for app scripts.
  await page.evaluate(axeSource);
  const result = await page.evaluate(() => window.axe.run({runOnly:{type:"tag",values:["wcag2a","wcag2aa","wcag21a","wcag21aa","wcag22aa"]}}));
  const violations = result.violations.map(v=>({id:v.id,impact:v.impact,targets:v.nodes.map(n=>n.target)}));
  report.push({name,viewport:page.viewportSize(),violations});
  console.log("MANAGED AXE " + JSON.stringify({name,violations}));
  assert.deepEqual(violations, [], name + ": all detected WCAG A/AA violations");
  assert.equal(await page.locator("main").count(), 1, name + ": one main landmark");
}
async function waitFor(page, condition, label) {
  const deadline = Date.now() + 100_000;
  while (Date.now() < deadline) {
    if (await condition()) return;
    await pause(2000);
    await page.reload();
  }
  throw Error("Scheduled workflow did not reach " + label);
}
async function queueInquiry(page, message) {
  await page.goto(base + "/support");
  const csrf = await page.locator('form[action="/support"] input[name="csrf_token"]').inputValue();
  await page.getByLabel("Customer message").fill(message);
  await Promise.all([page.waitForURL(/\/cases\/\d+/), page.getByRole("button",{name:"Queue inquiry"}).click()]);
  return {url:page.url(),csrf};
}
async function findApproval(page, caseUrl) {
  await page.goto(caseUrl);
  await waitFor(page, async()=>await page.locator("#related-approvals a").count() > 0, "pending support approval");
  return new URL(await page.locator("#related-approvals a").first().getAttribute("href"),base).href;
}
try {
  const admin = await signIn("admin");
  await admin.page.goto(base + "/operators");
  await scan(admin.page,"admin-operator-accounts");
  await checkShortSidebar(admin.page, "managed-short-sidebar", report);
  await admin.page.setViewportSize({width:390,height:844});
  await scan(admin.page,"mobile-admin-operator-accounts");
  await checkReflow(admin.page, "managed-admin-accounts", report, scan);
  await checkTextSpacing(admin.page, "managed-admin-accounts", report);
  const accounts = admin.page.getByRole("region",{name:"Managed operator accounts"});
  await accounts.focus();
  assert(await accounts.evaluate(el => document.activeElement === el));
  await checkFocusNotObscured(admin.page, "mobile-account-table-focus", report);
  assert(await accounts.evaluate(el => el.scrollWidth > el.clientWidth), "Expected scrollable mobile account table");
  await admin.page.keyboard.press("ArrowRight");
  // Poll from the test runner: waitForFunction uses eval under this CSP.
  const scrollDeadline = Date.now() + 2000;
  while (Date.now() < scrollDeadline && !(await accounts.evaluate(el => el.scrollLeft > 0))) {
    await pause(25);
  }
  assert(await accounts.evaluate(el => el.scrollLeft > 0), "Keyboard must scroll the account table");
  const auditor = await signIn("auditor");
  await auditor.page.getByRole("link",{name:"Review source conflicts"}).focus();
  await Promise.all([auditor.page.waitForNavigation(),auditor.page.keyboard.press("Enter")]);
  assert.equal(await auditor.page.getByLabel("Status").inputValue(),"source_conflict");
  assert.equal(await auditor.page.getByText("Recorded source conflicts",{exact:true}).count(),1);
  await scan(auditor.page,"managed-source-conflict-history");
  await checkReflow(auditor.page,"managed-source-conflict-history",report,scan);
  await checkTextSpacing(auditor.page,"managed-source-conflict-history",report);
  await auditor.page.goto(base + "/operations");
  assert.equal(await auditor.page.getByRole("link",{name:"Operator accounts"}).count(),0);
  assert.equal(await auditor.page.getByRole("link",{name:"New inquiry"}).count(),0);
  await scan(auditor.page,"auditor-operations");
  assert.equal((await auditor.page.goto(base + "/operators")).status(),403);
  const denialHeading = auditor.page.getByRole("heading", {level:1});
  await denialHeading.waitFor({state:"visible"});
  assert(await denialHeading.evaluate(el => document.activeElement === el),
    "Authorization error must focus its primary heading");
  await auditor.page.keyboard.press("Tab");
  assert.equal(await auditor.page.evaluate(() => document.activeElement.textContent.trim()),
    "Back to overview");
  await checkFocusNotObscured(auditor.page, "managed-denial-return-focus", report);
  await scan(auditor.page,"auditor-denied");
  await checkReflow(auditor.page, "managed-auditor-denied", report, scan);
  await admin.page.setViewportSize({width:1280,height:900});
  const staleAccount = await admin.context.newPage();
  await staleAccount.goto(base+"/operators");
  const row = admin.page.getByRole("row").filter({hasText:"ci-staging-auditor"});
  // The POST redirects to the same URL. Waiting for that URL alone can
  // resolve against the old document before the deferred focus script runs.
  await Promise.all([
    admin.page.waitForNavigation({waitUntil:"load"}),
    row.getByRole("button",{name:"Revoke sessions for ci-staging-auditor",exact:true}).click()
  ]);
  assert.equal(admin.page.url(),base+"/operators");
  const saved = admin.page.getByRole("heading",{name:"Account change saved"});
  assert(await saved.evaluate(el=>document.activeElement===el),
    "Committed account change must focus its confirmation heading");
  await scan(admin.page,"managed-admin-account-saved");
  await admin.page.reload();
  assert.equal(await saved.count(),0,"Saved notice must not replay after refresh");
  const staleRow = staleAccount.getByRole("row").filter({hasText:"ci-staging-auditor"});
  await staleRow.getByRole("combobox",{name:"Role for ci-staging-auditor",exact:true}).selectOption("support");
  await staleRow.getByRole("button",{name:"Change role for ci-staging-auditor",exact:true}).focus();
  await Promise.all([staleAccount.waitForNavigation(),staleAccount.keyboard.press("Enter")]);
  const accountError = staleAccount.getByRole("heading",{name:"Account change not saved"});
  assert(await accountError.evaluate(el=>document.activeElement===el));
  assert.equal(await staleRow.getByRole("combobox",{name:"Role for ci-staging-auditor",exact:true}).inputValue(),"auditor");
  await staleAccount.getByRole("link",{name:"Review current accounts"}).focus();
  await staleAccount.keyboard.press("Enter");
  assert.equal(await staleAccount.evaluate(()=>document.activeElement.id),"account-list");
  await scan(staleAccount,"managed-admin-stale-account");
  await staleAccount.close();
  await auditor.page.goto(base+"/operations");
  await auditor.page.waitForURL(base+"/login");
  const support = await signIn("support");
  await support.page.goto(base+"/support");
  await scan(support.page,"managed-support-form");
  await support.page.setViewportSize({width:390,height:844});
  await scan(support.page,"mobile-managed-support-form");
  await checkReflow(support.page,"managed-support-form", report, scan);
  assert(await support.page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),"Mobile support form overflows");
  // A real browser submission that passes native required validation but fails
  // server validation must keep the form, key, and useful input for correction.
  const form = support.page.locator('form[action="/support"]');
  const preservedKey = await form.locator('input[name="request_key"]').inputValue();
  await support.page.getByLabel("Order reference").fill("#SYNTH-FORM");
  await support.page.getByLabel("Customer email").fill("buyer@example.test");
  await support.page.getByLabel("Customer message").fill("   ");
  await Promise.all([support.page.waitForNavigation(),support.page.getByRole("button",{name:"Queue inquiry"}).click()]);
  const errorHeading = support.page.getByRole("heading",{name:"Check your inquiry"});
  assert(await errorHeading.evaluate(el=>document.activeElement===el));
  assert.equal(await support.page.getByLabel("Order reference").inputValue(),"#SYNTH-FORM");
  assert.equal(await form.locator('input[name="request_key"]').inputValue(),preservedKey);
  await support.page.getByRole("link",{name:/Customer message: Enter a customer message/}).focus();
  await support.page.keyboard.press("Enter");
  assert.equal(await support.page.evaluate(()=>document.activeElement.id),"message");
  await checkFocusNotObscured(support.page, "managed-support-correction-focus", report);
  await scan(support.page,"mobile-managed-support-validation");
  await checkReflow(support.page,"managed-support-validation", report, scan);
  await checkTextSpacing(support.page, "managed-support-validation", report);
  await support.page.getByLabel("Customer message").fill("Synthetic staging inquiry approved");
  const csrf = await form.locator('input[name="csrf_token"]').inputValue();
  await Promise.all([support.page.waitForURL(/\/cases\/\d+/),support.page.getByRole("button",{name:"Queue inquiry"}).click()]);
  const approved = {url:support.page.url(),csrf};
  // Reproduce a stale form with a saved key and different unsaved content.
  await support.page.goto(base+"/support");
  await form.locator('input[name="request_key"]').evaluate((el,key)=>{el.value=key;},preservedKey);
  await support.page.getByLabel("Customer message").fill("Synthetic separate draft");
  await Promise.all([support.page.waitForNavigation(),support.page.getByRole("button",{name:"Queue inquiry"}).click()]);
  const conflict = support.page.getByRole("heading",{name:"Check your inquiry"});
  assert(await conflict.evaluate(el=>document.activeElement===el));
  assert.equal(await support.page.getByRole("link",{name:"Review the saved inquiry"}).getAttribute("href"),new URL(approved.url).pathname);
  await scan(support.page,"managed-support-key-conflict");
  await checkReflow(support.page,"managed-support-key-conflict",report,scan);
  await support.page.getByRole("button",{name:"Prepare separate inquiry"}).focus();
  await Promise.all([support.page.waitForNavigation(),support.page.keyboard.press("Enter")]);
  const prepared = support.page.getByRole("heading",{name:"Separate inquiry prepared"});
  assert(await prepared.evaluate(el=>document.activeElement===el));
  assert.equal(await support.page.getByLabel("Customer message").inputValue(),"Synthetic separate draft");
  assert.notEqual(await form.locator('input[name="request_key"]').inputValue(),preservedKey);
  await scan(support.page,"managed-support-separate-draft");
  await checkReflow(support.page,"managed-support-separate-draft",report,scan);
  await checkTextSpacing(support.page,"managed-support-separate-draft",report);
  await support.page.setViewportSize({width:1280,height:900});
  await support.page.goto(base+"/queues/cases?q=STALE-MATCH-CI");
  const staleMatch = support.page.getByRole("row").filter({hasText:"No longer verified"});
  assert.equal(await staleMatch.count(),1);
  await staleMatch.getByRole("link",{name:/Case #/}).focus();
  await Promise.all([support.page.waitForURL(/\/cases\/\d+/),support.page.keyboard.press("Enter")]);
  assert(await support.page.getByRole("status").filter({hasText:"Order match is no longer verified"}).isVisible());
  assert(await support.page.getByRole("heading",{name:"Historical draft response"}).isVisible());
  assert.equal(await support.page.locator('a[href^="/orders/"]').count(),0);
  await scan(support.page,"managed-stale-order-case");
  const staleMatchApproval = await findApproval(support.page,support.page.url());
  await support.page.goto(staleMatchApproval);
  assert(await support.page.getByRole("status").filter({hasText:"Order match is no longer verified"}).isVisible());
  assert.equal(await support.page.getByRole("link",{name:/Open current order/}).count(),0);
  assert(!(await support.page.locator("main").innerText()).includes("98.76"));
  await scan(support.page,"managed-stale-order-approval");
  await support.page.goto(base+"/queues/cases?q=LATE-MATCH-CI");
  await support.page.getByRole("link",{name:/Case #/}).click();
  const lateApproval = await findApproval(support.page,support.page.url());
  await support.page.goto(lateApproval);
  assert.equal(await support.page.getByRole("button",{name:"Confirm order link and create pending review"}).count(),0);
  const rejected = await queueInquiry(support.page,"Synthetic staging inquiry rejected");
  // Exercise the actual app refresh script with its strict CSP intact.
  await Promise.all([support.page.waitForNavigation(),support.page.getByRole("button",{name:"Refresh status"}).click()]);
  const approveUrl = await findApproval(support.page,approved.url);
  const rejectUrl = await findApproval(support.page,rejected.url);
  await support.page.goto(approveUrl);
  assert.equal(await support.page.getByRole("button",{name:"Approve mock action"}).count(),0);
  assert.equal(await support.page.getByRole("button",{name:"Reject",exact:true}).count(),0);
  const forbidden = await support.page.request.post(new URL(new URL(approveUrl).pathname+"/decision",base).href,
    {form:{decision:"approved",csrf_token:approved.csrf},maxRedirects:0});
  assert.equal(forbidden.status(),403);
  await scan(support.page,"managed-support-readonly-approval");
  const reviewer = await signIn("reviewer");
  assert.equal((await reviewer.page.goto(base+"/support")).status(),403);
  await reviewer.page.goto(lateApproval);
  const linkOrder = reviewer.page.getByRole("button",{name:"Confirm order link and create pending review"});
  await linkOrder.waitFor({state:"visible"});
  await scan(reviewer.page,"managed-reviewer-late-order-link");
  await checkReflow(reviewer.page,"managed-reviewer-late-order-link",report,scan);
  await linkOrder.focus();
  await checkFocusNotObscured(reviewer.page,"managed-reviewer-late-order-link-focus",report);
  await Promise.all([reviewer.page.waitForNavigation({waitUntil:"load"}),reviewer.page.keyboard.press("Enter")]);
  assert.notEqual(new URL(reviewer.page.url()).pathname,new URL(lateApproval).pathname);
  assert(await reviewer.page.getByRole("button",{name:"Approve mock action"}).isVisible());
  assert.equal(await reviewer.page.getByRole("button",{name:"Confirm order link and create pending review"}).count(),0);
  await scan(reviewer.page,"managed-reviewer-late-order-pending-replacement");
  await reviewer.page.goto(rejectUrl);
  await scan(reviewer.page,"managed-reviewer-pending");
  await reviewer.page.setViewportSize({width:390,height:844});
  await scan(reviewer.page,"mobile-managed-reviewer-pending");
  await checkReflow(reviewer.page,"managed-reviewer-pending", report, scan);
  await checkTextSpacing(reviewer.page, "managed-reviewer-pending", report);
  const staleDecision = await reviewer.context.newPage();
  await staleDecision.goto(rejectUrl);
  const rejectButton = reviewer.page.getByRole("button",{name:"Reject",exact:true});
  await rejectButton.focus();
  await Promise.all([reviewer.page.waitForNavigation(),reviewer.page.keyboard.press("Enter")]);
  assert(await reviewer.page.getByText(/Rejected by ci-staging-reviewer/).count()>0);
  await scan(reviewer.page,"managed-reviewer-rejected");
  await staleDecision.getByRole("button",{name:"Approve mock action"}).focus();
  await Promise.all([staleDecision.waitForNavigation(),staleDecision.keyboard.press("Enter")]);
  const conflictHeading = staleDecision.getByRole("heading",{name:"Decision not saved"});
  assert(await conflictHeading.evaluate(el=>document.activeElement===el));
  assert(await staleDecision.getByText(/Rejected by ci-staging-reviewer/).count()>0);
  await staleDecision.getByRole("link",{name:"Review current decision and recovery"}).focus();
  await staleDecision.keyboard.press("Enter");
  assert.equal(await staleDecision.evaluate(()=>document.activeElement.id),"approval-actions");
  await scan(staleDecision,"managed-reviewer-stale-decision");
  await staleDecision.close();
  await reviewer.page.goto(approveUrl);
  const approveButton = reviewer.page.getByRole("button",{name:"Approve mock action"});
  await approveButton.focus();
  await Promise.all([reviewer.page.waitForNavigation(),reviewer.page.keyboard.press("Enter")]);
  await waitFor(reviewer.page,async()=>await reviewer.page.getByText("Mock action completed.",{exact:false}).count()>0,"mock action completion");
  await scan(reviewer.page,"managed-reviewer-completed");
  await support.context.close();
  await reviewer.context.close();
  console.log("PASS: real Chromium staging role visibility, permission error, revocation and managed screen accessibility; scheduled support triage, reviewer rejection and approved mock execution");
  await admin.context.close();
  await auditor.context.close();
} finally {
  writeFileSync("managed-accessibility-report.json",JSON.stringify(report,null,2));
  await browser.close();
}
