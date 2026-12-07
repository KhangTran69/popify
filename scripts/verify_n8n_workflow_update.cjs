"use strict";
// Execute only in the stopped disposable CI n8n volume, never a deployed host.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const crypto = require("node:crypto");
const { updateWorkflows, runN8n } = require("./n8n-workflows.cjs");
if (process.env.POPIFY_CONFIRM_DISPOSABLE !== "1") throw new Error("Disposable confirmation required");
const state = "/home/node/.n8n";
const bundle = "/workflows";
const marker = state + "/commerceops-workflows-sha";
const pending = state + "/commerceops-workflows-pending";
const backup = state + "/commerceops-before-update.json";
assert.ok(fs.statSync(state + "/database.sqlite").size);
assert.ok(!fs.existsSync(pending));
const initial = fs.readFileSync(marker, "utf8");
// Simulate a prior bundle marker in this isolated state without changing the
// actual workflow definitions or business data. Real export and import run.
fs.writeFileSync(marker, "0".repeat(64));
assert.throws(() => updateWorkflows(state, bundle, args => {
  runN8n(args);
  if (args[0] === "import:workflow") throw new Error("synthetic interruption");
}), /synthetic interruption/);
assert.equal(fs.readFileSync(marker, "utf8"), "0".repeat(64));
assert.equal(fs.readFileSync(pending, "utf8"), initial);
const digest = () => crypto.createHash("sha256").update(fs.readFileSync(backup)).digest("hex");
const original = digest();
updateWorkflows(state, bundle, args => {
  assert.notEqual(args[0], "export:workflow");
  runN8n(args);
});
assert.equal(digest(), original);
assert.equal(fs.readFileSync(marker, "utf8"), initial);
assert.ok(!fs.existsSync(pending));
console.log("PASS: interrupted real n8n import preserves pre-update export and resumes publication");
