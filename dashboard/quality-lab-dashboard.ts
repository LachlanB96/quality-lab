// quality-lab-dashboard.ts: Quality Lab's dashboard on the Dashboards server, at /d/quality-lab: its view as data
// (@Dashboards:view), which the server draws, its home card too. The owner's 1a of 2026-11-18: built in this repo.
//
// It counts nothing itself. The numbers are the lab's engine's, `ql status` (qualitylab/status.py), shaped by the
// same code that builds the report page, so the page and this dashboard can't disagree. The engine is Python and
// takes a couple of seconds, so its answer is kept in ctx.state until a file it reads changes.
import { execFile } from "child_process";
import fs from "fs";
import path from "path";
import type { Ctx } from "@Dashboards/contract";
import { counting, type View, type Pane, type Row, type Run, type Stat, type Tone } from "@Dashboards/view";

/** What `ql status` gives (qualitylab/status.py) */
export interface RunSummary { id: string; target: string; started: string; wall: number; total: number; passed: number; failed: number; known: number; skipped: number; fixed: number; green: boolean }
export interface Latest extends RunSummary { label: string; workers: number; failing: { id: string; msg: string }[] }
export interface Finding { id: string; title: string; severity: string; area: string; status: "open" | "fixed" | "unseen" | "untested"; found: string; fixed?: string | null; seen?: number | null }
export interface Flaky { id: string; target: string; runs: number; fails: number; flips: number; sequence: string }
export interface Status {
  generated: string;
  /** The day the live demo went offline, "" while it's up */
  demo_paused: string;
  latest: { local?: Latest; live?: Latest };
  runs: RunSummary[];
  run_count: number;
  findings: Finding[];
  flaky: Flaky[];
  analysis: { generated: string; model: string; headline: string } | null;
  suggestions: { open: { id: string; title: string; kind: string; effort: string; proposed: string }[]; decided: number };
  eval: { record: string; title: string; repeats: number; cases: number; metrics: { key: string; label: string }[]; variants: { name: string; scores: Record<string, number> }[] } | null;
  review: { total: number; reviewed: number; rewritten: number };
}
/** What the view uses of its ctx: its folder and the state kept across draws */
type ViewCtx = Pick<Ctx, "dir" | "state">;

/** The lab the page reads: the repo this module sits in (ctx.dir is its folder, a made-up lab's in a test) */
const labOf = (ctx: ViewCtx): string => path.resolve(ctx.dir, "..");
/** The Python that runs the engine: this repo's own environment (uv sync makes it) */
const CODE = path.resolve(__dirname, "..");
const PYTHON = process.platform === "win32" ? path.join(CODE, ".venv", "Scripts", "python.exe") : path.join(CODE, ".venv", "bin", "python");
/** Where the engine reads whether there's a live demo (LIVE_PAUSED): code, so the engine's own, whichever lab it reads */
const TARGETS = path.join(CODE, "qualitylab", "spirescape", "server.py");

/** What a change to redraws an open page: the records, the owner's decisions and the demo going or coming back */
export const watch = ["../history", "../findings.json", "../suggestions.json", "../review.json", "../qualitylab/spirescape/server.py"];

/** The files the engine reads, each with when it last changed and its size: its answer holds while this does */
function signature(lab: string): string {
  const files = [TARGETS, ...["findings.json", "suggestions.json", "review.json", "evals/email_triage/cases.json"].map(f => path.join(lab, f))];
  for (const d of ["history/runs", "history/analysis", "history/evals"]) {
    const dir = path.join(lab, d);
    if (fs.existsSync(dir)) files.push(...fs.readdirSync(dir).filter(f => f.endsWith(".json")).map(f => path.join(dir, f)));
  }
  return files.map(f => { try { const s = fs.statSync(f); return `${f}:${s.mtimeMs}:${s.size}`; } catch { return `${f}:-`; } }).join("\n");
}

/** The engine's answer for a lab; a failure throws with what it said, failing the page */
export function readStatus(lab: string): Promise<Status> {
  if (!fs.existsSync(PYTHON)) return Promise.reject(new Error(`no Python environment at ${PYTHON}: run uv sync in ${CODE}`));
  return new Promise((resolve, reject) => {
    execFile(PYTHON, ["-m", "qualitylab.cli", "status", "--root", lab], { cwd: CODE, timeout: 60_000, windowsHide: true, maxBuffer: 64 * 1024 * 1024 },
      (err, stdout, stderr) => {
        if (err) return reject(new Error(`ql status failed: ${(stderr || err.message).trim().split("\n").pop()}`));
        try { resolve(JSON.parse(stdout) as Status); }
        catch { reject(new Error(`ql status gave no JSON: ${stdout.slice(0, 200)}`)); }
      });
  });
}

async function cached(ctx: ViewCtx): Promise<Status> {
  const lab = labOf(ctx), sig = signature(lab);
  const kept = ctx.state.status as { sig: string; status: Status } | undefined;
  if (kept && kept.sig === sig) return kept.status;
  const status = await readStatus(lab);
  ctx.state.status = { sig, status };
  return status;
}

const at = (iso: string): number => Date.parse(iso);
const day = (iso: string): string => iso.slice(0, 10);
const pct = (x: number | null | undefined): string => x == null ? "—" : `${(x * 100).toFixed(1).replace(/\.0$/, "")}%`;
const short = (id: string): string => id.replace(/^tests\//, "");

const SEVERITY: Record<string, number> = { high: 0, medium: 1, low: 2, cosmetic: 3 };
const FINDING_TONE: Record<Finding["status"], Tone> = { open: "bad", unseen: "muted", untested: "warn", fixed: "good" };

function runWords(r: Latest, now: number): Run[] {
  return [
    { t: `${r.passed} passed`, b: true }, { t: `, ${r.failed} failed` + (r.fixed ? `, ${r.fixed} known bugs now passing` : "") + `, ${r.known} known bugs, ${r.skipped} skipped, ` },
    counting(at(r.started), "ago", now, { faint: true }),
  ];
}

function targetStat(name: string, r: Latest | undefined, now: number): Stat {
  if (!r) return { value: "—", label: name, sub: "no run recorded", tone: "muted" };
  return { value: `${r.passed}/${r.passed + r.failed + r.fixed}`, label: name, sub: [counting(at(r.started), "ago", now)], tone: r.green ? "good" : "bad",
    tip: `${r.known} known bugs pinned, ${r.skipped} skipped, ${r.wall}s on ${r.workers || 1} workers` };
}

/** The live demo's stat: its last run, and while the demo is offline since when, as no newer run is coming */
function liveStat(s: Status, now: number): Stat {
  const stat = targetStat("Live demo", s.latest.live, now);
  return s.demo_paused ? { ...stat, sub: `offline since ${s.demo_paused}`, tone: "muted" } : stat;
}

export function draw(s: Status, now: number): View {
  const { local, live } = s.latest;
  const failing = [...(local?.failing ?? []).map(f => ({ ...f, target: "local" })), ...(live?.failing ?? []).map(f => ({ ...f, target: "live" }))];
  const open = s.findings.filter(f => f.status === "open");
  const panes: Pane[] = [];

  if (failing.length) panes.push({ key: "failing", title: "Failing in the latest runs", blocks: [{ kind: "rows", items: failing.map(f => ({
    title: short(f.id), sub: f.msg.split("\n")[0], tags: [{ text: f.target, tone: "bad" }], tone: "bad",
  })) }] });

  panes.push({ key: "runs", title: "Recorded runs", meta: `the last ${s.runs.length} of ${s.run_count}`, blocks: [{ kind: "table",
    columns: [{ title: "When" }, { title: "Target" }, { title: "Passed", right: true }, { title: "Failed", right: true }, { title: "Known bugs", right: true }, { title: "Skipped", right: true }, { title: "Took", right: true }],
    rows: s.runs.map((r): Row => ({ cells: [[counting(at(r.started), "ago", now)], r.target, String(r.passed), String(r.failed + r.fixed), String(r.known), String(r.skipped), `${Math.round(r.wall)}s`],
      tone: r.green ? undefined : "bad", tip: r.id })),
    limit: 8 }] });

  panes.push({ key: "findings", title: "Findings", meta: `${open.length} open of ${s.findings.length}`, blocks: [{ kind: "table",
    columns: [{ title: "Bug" }, { title: "What", clip: true }, { title: "Severity" }, { title: "Status" }],
    rows: [...s.findings].sort((a, b) => (a.status === "fixed" ? 1 : 0) - (b.status === "fixed" ? 1 : 0) || (SEVERITY[a.severity] ?? 9) - (SEVERITY[b.severity] ?? 9) || a.id.localeCompare(b.id))
      .map((f): Row => ({ cells: [f.id, f.title, f.severity, { tag: { text: f.status === "fixed" && f.fixed ? `fixed ${f.fixed}` : f.status, tone: FINDING_TONE[f.status] } }],
        tip: `${f.area}, found ${f.found}` + (f.seen ? `; seen ${f.seen} times in the latest live run` : "") })) }] });

  panes.push({ key: "flaky", title: "Flaky tests", meta: "passed and failed within a target's last 20 runs", blocks: s.flaky.length
    ? [{ kind: "rows", items: s.flaky.map(f => ({ title: short(f.id), sub: [{ t: f.sequence, mono: true }], when: `${f.fails} of ${f.runs}`, tags: [{ text: f.target }], tone: "warn" as Tone })) }]
    : [{ kind: "words", text: "None in the recorded runs.", as: "empty" }] });

  const review: Pane["blocks"] = [];
  if (s.analysis) review.push({ kind: "words", text: [{ t: s.analysis.headline }, { t: `  ${s.analysis.model}, ${day(s.analysis.generated)}`, faint: true }] });
  else review.push({ kind: "words", text: "No AI review recorded yet (ql analyse).", as: "empty" });
  review.push(s.suggestions.open.length
    ? { kind: "rows", items: s.suggestions.open.map(g => ({ lead: g.id, title: g.title, tags: [{ text: g.kind }, { text: g.effort, tone: "muted" as Tone }], when: g.proposed })) }
    : { kind: "words", text: `No suggestion waits on a decision (${s.suggestions.decided} decided).`, as: "empty" });
  panes.push({ key: "review", title: "AI review", meta: `${s.suggestions.open.length} suggestions open, ${s.suggestions.decided} decided`, blocks: review });

  if (s.eval) {
    const e = s.eval;
    panes.push({ key: "eval", title: "Email triage eval", meta: `${e.record}: ${e.cases} made-up mails, ${e.repeats} repeats a cut`, blocks: [
      { kind: "words", text: e.title, as: "note" },
      { kind: "table", columns: [{ title: "Score" }, ...e.variants.map(v => ({ title: v.name === "full" ? "whole body" : `${v.name} chars`, right: true as const }))],
        rows: e.metrics.map((m): Row => ({ cells: [m.label, ...e.variants.map(v => pct(v.scores[m.key]))] })) },
    ] });
  }

  panes.push({ key: "commands", title: "Commands", blocks: [{ kind: "commands", items: [
    { command: "uv run pytest tests -n 4", note: "the check: the local target, from SPIRESCAPE_REPO" },
    { command: "uv run ql run --target local", note: "a recorded run into history/runs" },
    ...(s.demo_paused ? [] : [{ command: "uv run ql pull", note: "CI's nightly live runs into history/runs" }]),
    { command: "uv run ql analyse", note: "the AI review (omp; QL_OMP)" },
    { command: "uv run ql build", note: "the report page, into build/" },
  ] }] });

  const reviewed = s.review.reviewed + s.review.rewritten;
  return {
    hero: {
      title: failing.length ? `${failing.length} test${failing.length === 1 ? "" : "s"} failing in the latest runs` : "The latest runs are green",
      sub: [{ t: "local ", faint: true }, ...(local ? runWords(local, now) : [{ t: "none recorded" }]), { t: "  ·  live ", faint: true }, ...(live ? runWords(live, now) : [{ t: "none recorded" }])],
    },
    stats: [
      targetStat("Local", local, now),
      liveStat(s, now),
      { value: String(open.length), label: "Open findings", tone: open.some(f => f.severity === "high") ? "bad" : open.length ? "warn" : "good", tip: open.map(f => f.id).join(", ") },
      { value: String(s.flaky.length), label: "Flaky tests", tone: s.flaky.length ? "warn" : "good" },
      { value: String(s.suggestions.open.length), label: "Suggestions open" },
      { value: `${reviewed}/${s.review.total}`, label: "Tests the owner reviewed", tone: "muted", tip: `${s.review.rewritten} rewritten (ql review)` },
    ],
    panes,
  };
}

export async function view(ctx: ViewCtx): Promise<View> {
  return draw(await cached(ctx), Date.now());
}
