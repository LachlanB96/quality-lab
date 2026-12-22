// The dashboard's view(ctx) on a made-up lab and on this repo's own records, through serverCtx in megaproject/dom.ts
// and held to @Dashboards:view's viewProblem. The numbers are ql status's (qualitylab/status.py, tested under pytest);
// what's here is that the page says them, a failing run and an open finding among them, keeps the engine's answer
// until a record changes, and fails out loud when the engine can't read the lab.
import test, { after } from "node:test";
import assert from "node:assert/strict";
import fs from "fs";
import os from "os";
import path from "path";
import { names } from "megaproject";
import { serverCtx } from "megaproject/dom.ts";
import { registered } from "@Dashboards/registry";
import { heldProblem, type View } from "@Dashboards/view";
import { draw, readStatus, view } from "./quality-lab-dashboard";

const MODULE = path.join(__dirname, "quality-lab-dashboard.ts");
const REPO = path.resolve(__dirname, "..");
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), "ql-dash-"));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const t = (id: string, outcome: string, message = "") => ({ id, outcome, duration: 0.1, layer: "integration", area: "combat", message });
function run(id: string, target: string, started: string, tests: object[]) {
  return { schema: 1, id, target, started, wall: 40.5, workers: 4, label: "manual", env: {}, tests };
}

/** A lab of its own: two runs, the live one failing a test, one open finding pinned by an xfail, one fixed */
function lab(name: string): { dir: string; root: string } {
  const root = path.join(TMP, name), runs = path.join(root, "history", "runs");
  fs.mkdirSync(runs, { recursive: true });
  fs.writeFileSync(path.join(runs, "20261117T010000Z-local.json"), JSON.stringify(run("20261117T010000Z-aa", "local", "2026-11-17T01:00:00+00:00",
    [t("tests/spirescape/test_combat.py::test_a_rat_bites", "passed"), t("tests/spirescape/test_chat.py::test_flood", "xfailed", "BUG-005: no rate limit")])));
  fs.writeFileSync(path.join(runs, "20261118T010000Z-live.json"), JSON.stringify(run("20261118T010000Z-bb", "live", "2026-11-18T01:00:00+00:00",
    [t("tests/spirescape/test_combat.py::test_a_rat_bites", "failed", "AssertionError: lost the rat fight\nmore"), t("tests/spirescape/test_chat.py::test_flood", "xfailed", "BUG-005: no rate limit")])));
  fs.writeFileSync(path.join(root, "findings.json"), JSON.stringify({ findings: [
    { id: "BUG-005", title: "No chat rate limit", severity: "medium", area: "chat", found: "2026-10-04" },
    { id: "BUG-006", title: "Sockets leak", severity: "low", area: "session", found: "2026-10-05", fixed: "2026-11-09" },
  ] }));
  fs.writeFileSync(path.join(root, "suggestions.json"), JSON.stringify({ suggestions: [
    { id: "S-001", status: "open", title: "Make the energy test deterministic", kind: "flakiness", effort: "small", proposed: "2026-10-04" },
    { id: "S-002", status: "rejected", title: "Drop the live target", kind: "speed", effort: "small", proposed: "2026-10-04" },
  ] }));
  const dir = path.join(root, "dashboard");
  fs.mkdirSync(dir);
  return { dir, root };
}

const ctxFor = (dir: string, state: Record<string, unknown> = {}) => serverCtx(MODULE, { vault: path.join(TMP, "vault"), projects: TMP, dir, state });
const said = (v: unknown): string => JSON.stringify(v);

test("the Dashboards server lists this module as /d/quality-lab", () => {
  const cfg = registered(names(), { from: REPO });
  assert.deepEqual([cfg.dashboards["quality-lab"]?.project, cfg.dashboards["quality-lab"]?.file], ["Quality Lab", MODULE]);
});

test("a made-up lab: the failing live test leads, the open finding and the open suggestion are on the page", async () => {
  const v = await view(ctxFor(lab("made-up").dir));
  assert.equal(heldProblem(v), null);
  assert.match(String(v.hero?.title), /1 test failing/);
  const failing = v.panes.find(p => p.key === "failing");
  assert.ok(failing && said(failing).includes("spirescape/test_combat.py::test_a_rat_bites") && said(failing).includes("lost the rat fight"));
  assert.ok(!said(failing).includes("more"), "a failure's first line only");
  const stats = Object.fromEntries((v.stats ?? []).map(s => [s.label, s]));
  assert.deepEqual([stats["Local"].value, stats["Local"].tone, stats["Live demo"].value], ["1/1", "good", "0/1"]);
  assert.deepEqual([stats["Open findings"].value, stats["Suggestions open"].value], ["1", "1"]);
  const findings = said(v.panes.find(p => p.key === "findings")!);
  assert.ok(findings.includes("BUG-005") && findings.includes("fixed 2026-11-09"));
  assert.ok(said(v.panes.find(p => p.key === "review")!).includes("Make the energy test deterministic"));
  assert.ok(!said(v).includes("Drop the live target"), "a decided suggestion isn't waiting");
});

test("the live stat is its last run's while the demo is up, and says since when it's been offline", async () => {
  const s = await readStatus(lab("paused").root);
  assert.equal(typeof s.demo_paused, "string", "the engine says whether there's a demo");
  const up = draw({ ...s, demo_paused: "" }, Date.now()), offline = draw({ ...s, demo_paused: "2026-12-14" }, Date.now());
  assert.equal(heldProblem(offline), null);
  const live = (v: View) => v.stats!.find(x => x.label === "Live demo")!;
  assert.deepEqual([live(up).tone, live(offline).tone, live(offline).sub], ["bad", "muted", "offline since 2026-12-14"]);
  assert.ok(said(up).includes("ql pull") && !said(offline).includes("ql pull"), "with no demo CI has no live runs to pull");
});

test("the engine's answer is kept until a record changes", async () => {
  const { dir, root } = lab("kept"), state: Record<string, unknown> = {};
  await view(ctxFor(dir, state));
  const first = state.status;
  await view(ctxFor(dir, state));
  assert.equal(state.status, first, "nothing changed, so the engine wasn't asked again");
  fs.writeFileSync(path.join(root, "suggestions.json"), JSON.stringify({ suggestions: [] }));
  const v = await view(ctxFor(dir, state));
  assert.notEqual(state.status, first);
  assert.equal(v.stats?.find(s => s.label === "Suggestions open")?.value, "0");
});

test("a run record the engine can't read fails the page, saying why", async () => {
  const { dir, root } = lab("broken");
  fs.writeFileSync(path.join(root, "history", "runs", "20261118T020000Z-local.json"), JSON.stringify({ schema: 1, id: "x", target: "local", tests: [t("a", "passed")] }));
  await assert.rejects(view(ctxFor(dir)), /ql status failed: KeyError: 'started'/);
});

test("this repo's own records draw a page the server takes", async () => {
  const v = await view(ctxFor(__dirname));
  assert.equal(heldProblem(v), null);
  assert.ok(v.panes.some(p => p.key === "eval"), "the newest eval record has its pane");
});
