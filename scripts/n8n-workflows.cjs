"use strict";
// Retain the pre-update export across partial imports/publication and commit
// the workflow marker only when every bundled workflow has been published.
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const { spawnSync } = require("node:child_process");

function fingerprint(workflows) {
  const hash = crypto.createHash("sha256");
  for (const file of workflows) hash.update(fs.readFileSync(file));
  return hash.digest("hex");
}

function syncFile(file) {
  const fd = fs.openSync(file, "r");
  try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
}

function publishFile(temporary, destination) {
  syncFile(temporary);
  fs.renameSync(temporary, destination);
  syncFile(path.dirname(destination));
}

function writeMarker(file, value) {
  const temporary = file + ".tmp";
  fs.writeFileSync(temporary, value, { mode: 0o600 });
  publishFile(temporary, file);
}

function readMarker(file) {
  if (!fs.existsSync(file)) return null;
  const value = fs.readFileSync(file, "utf8");
  if (!/^[a-f0-9]{64}$/.test(value)) throw new Error("Invalid n8n workflow update marker");
  return value;
}

function runN8n(args) {
  const result = spawnSync("n8n", args, { stdio: "inherit" });
  if (result.error || result.status !== 0) throw new Error("n8n workflow command failed");
}

function updateWorkflows(state, workflowDir, run = runN8n) {
  const files = fs.readdirSync(workflowDir).filter(name => name.endsWith(".json")).sort()
    .map(name => path.join(workflowDir, name));
  if (!files.length) throw new Error("No bundled n8n workflows");
  const ids = files.map(file => JSON.parse(fs.readFileSync(file, "utf8")).id);
  if (ids.some(id => typeof id !== "string" || !/^[A-Za-z0-9_-]+$/.test(id)) ||
      new Set(ids).size !== ids.length) {
    throw new Error("Invalid bundled n8n workflow identity");
  }
  const desired = fingerprint(files);
  const marker = path.join(state, "commerceops-workflows-sha");
  const pending = path.join(state, "commerceops-workflows-pending");
  const backup = path.join(state, "commerceops-before-update.json");
  const completed = readMarker(marker);
  let inProgress = readMarker(pending);
  if (inProgress && inProgress === completed) {
    // Publication committed, but the process stopped before journal cleanup.
    fs.unlinkSync(pending);
    syncFile(state);
    inProgress = null;
  }
  if (inProgress && inProgress !== desired) {
    throw new Error("Interrupted n8n workflow update requires its original bundle");
  }
  if (completed === desired) return;
  if (!inProgress) {
    if (fs.existsSync(path.join(state, "database.sqlite"))) {
      const temporary = backup + ".tmp.json";
      // Import has not started; a failed export can safely be retried.
      fs.rmSync(temporary, { force: true });
      run(["export:workflow", "--all", "--output=" + temporary]);
      if (!fs.statSync(temporary).size) throw new Error("Empty n8n pre-update export");
      publishFile(temporary, backup);
    }
    // The journal must survive before the first potentially partial import.
    writeMarker(pending, desired);
  }
  run(["import:workflow", "--separate", "--input=" + workflowDir]);
  for (const id of ids) run(["publish:workflow", "--id=" + id]);
  writeMarker(marker, desired);
  fs.unlinkSync(pending);
  syncFile(state);
}

module.exports = { updateWorkflows, runN8n };
if (require.main === module) {
  try { updateWorkflows("/home/node/.n8n", "/workflows"); }
  catch (error) { console.error("n8n workflow startup refused:", error.message); process.exitCode = 2; }
}
