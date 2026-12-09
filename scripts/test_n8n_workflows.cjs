"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { updateWorkflows } = require("./n8n-workflows.cjs");

function fixture(t, existing = true) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "popify-workflows-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const state = path.join(root, "state");
  const workflows = path.join(root, "workflows");
  fs.mkdirSync(state);
  fs.mkdirSync(workflows);
  const file = path.join(workflows, "one.json");
  fs.writeFileSync(file, JSON.stringify({ id: "one", name: "new" }));
  fs.writeFileSync(path.join(workflows, "two.json"), JSON.stringify({ id: "two" }));
  if (existing) fs.writeFileSync(path.join(state, "database.sqlite"), "prior state");
  const marker = path.join(state, "commerceops-workflows-sha");
  const pending = path.join(state, "commerceops-workflows-pending");
  const backup = path.join(state, "commerceops-before-update.json");
  return { state, workflows, file, marker, pending, backup };
}

test("interrupted publication keeps original export and retries the same bundle", t => {
  const f = fixture(t);
  const calls = [];
  const interrupted = args => {
    calls.push(args[0]);
    if (args[0] === "export:workflow") fs.writeFileSync(args[2].slice(9), "original export");
    if (args[0] === "publish:workflow") throw new Error("interrupted");
  };
  assert.throws(() => updateWorkflows(f.state, f.workflows, interrupted), /interrupted/);
  assert.equal(fs.readFileSync(f.backup, "utf8"), "original export");
  assert.ok(fs.existsSync(f.pending));
  assert.ok(!fs.existsSync(f.marker));
  const original = fs.readFileSync(f.file, "utf8");
  fs.writeFileSync(f.file, JSON.stringify({ id: "one", name: "different bundle" }));
  assert.throws(() => updateWorkflows(f.state, f.workflows, () => assert.fail()), /original bundle/);
  fs.writeFileSync(f.file, original);
  const resumed = [];
  updateWorkflows(f.state, f.workflows, args => resumed.push(args[0]));
  assert.deepEqual(resumed, ["import:workflow", "publish:workflow", "publish:workflow"]);
  assert.equal(fs.readFileSync(f.backup, "utf8"), "original export");
  assert.ok(fs.existsSync(f.marker));
  assert.ok(!fs.existsSync(f.pending));
  // A crash after committing the marker is only a journal cleanup.
  fs.copyFileSync(f.marker, f.pending);
  updateWorkflows(f.state, f.workflows, () => assert.fail());
  assert.ok(!fs.existsSync(f.pending));
  assert.deepEqual(calls, ["export:workflow", "import:workflow", "publish:workflow"]);
});

test("failed export cannot start import or overwrite a usable export", t => {
  const f = fixture(t);
  fs.writeFileSync(f.backup, "previous export");
  assert.throws(() => updateWorkflows(f.state, f.workflows, args => {
    assert.equal(args[0], "export:workflow");
    fs.writeFileSync(args[2].slice(9), "partial export");
    throw new Error("export failed");
  }), /export failed/);
  assert.equal(fs.readFileSync(f.backup, "utf8"), "previous export");
  assert.ok(!fs.existsSync(f.pending));
});

test("interrupted first installation does not export partially imported state", t => {
  const f = fixture(t, false);
  assert.throws(() => updateWorkflows(f.state, f.workflows, args => {
    assert.equal(args[0], "import:workflow");
    fs.writeFileSync(path.join(f.state, "database.sqlite"), "partial state");
    throw new Error("interrupted");
  }), /interrupted/);
  updateWorkflows(f.state, f.workflows, args => assert.notEqual(args[0], "export:workflow"));
  assert.ok(!fs.existsSync(f.backup));
  assert.ok(!fs.existsSync(f.pending));
});
