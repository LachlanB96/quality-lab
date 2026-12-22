"""Evals for the email dashboard's AI classifier, run through its real code path.

The classifier (in the private Comms repo, located by EMAIL_DASHBOARD_DIR) sends batches of emails to
Claude Haiku and gets back a category, a job status, an importance, whether the sender expects a reply
and maybe a calendar event. Here it classifies a labelled, made-up inbox (evals/email_triage/cases.json)
under named variants, several times each, and the answers are scored against the gold labels.

There are two evals, one per judge. The Python judge is `classify.llm_verdicts`, imported, and is what
production runs. The TypeScript judge is `judge.ts`, its port, asked through `bun judge.ts verdicts`, and
is what production moves to once the two agree. Both get the same cases, cuts and scoring, and
`agreement` (`ql agree`) sets one record beside another: each score with the spread of its repeats and
the chance of a gap that wide, and case by case where the two answered differently.

Variants change one thing: how many characters of each body the model sees, a list of cuts with "full"
for the whole body. Production's cut is the classifier's own BODY_CHARS (600 until November 2026, then
1,500). ATS emails often put the interview date further in than 600, and the long cases put it at every
length up to past 4,000.

Every miss is then sorted into one of three kinds:
  - product issue: the code around the model got in the way (the deciding text was cut off), or the
    instructions were clear and the model still got it wrong
  - prompt gap: the instructions never told the model how to handle this case
  - rubric gap: the gold label itself is wrong or arguable
Truncation is detected by code. The rest are sorted by a Claude Sonnet judge, one sentence each.

Each variant also records what its calls cost in tokens (a longer cut is paid on every mail), how well
the certainty Haiku gives each date matches how often those dates are right, and the reply score on
each tagged group of cases. An experiment (a classifier on a branch, say) and a judge that isn't
production's are recorded beside the page's history rather than in it, so the page keeps showing the
production classifier.
"""
from __future__ import annotations

import concurrent.futures as cf
import importlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from collections import Counter
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

from ..omp import OmpError, ask, find_omp

ROOT = Path(__file__).resolve().parent.parent.parent
CASES = ROOT / "evals" / "email_triage" / "cases.json"
EVALS = ROOT / "history" / "evals"
EXPERIMENTS = EVALS / "experiments"  # build.py reads only the newest record directly in EVALS
JUDGES = ("python", "typescript")
PRODUCTION_JUDGE = "python"  # what Comms' main runs; judge.ts takes over once the two are shown to agree
MODEL, BATCH, TIMEOUT = "haiku", 12, 180  # Comms' config.json: classify.model, classify.batchSize, classify.timeoutSeconds
WHOLE = 2**53 - 1  # the cut for a whole body: past the end of any, and the largest whole number JSON gives judge.ts exactly
MIN_REPEATS = 4  # to compare two records: with 3 a side even the widest gap comes up by chance 1 time in 10
RARE = 0.05  # a gap chance makes less often than this is the judges', not the noise's
BANDS = ((0, 60), (60, 70), (70, 80), (80, 90), (90, 95), (95, 101))  # certainty bands, upper bound excluded

METRICS = [
    {"key": "category", "label": "Category right"},
    {"key": "job_status", "label": "Job status right"},
    {"key": "event_recall", "label": "Dates caught"},
    {"key": "event_precision", "label": "Calendar entries right"},
    {"key": "urgent", "label": "Urgent flag right"},
    {"key": "reply", "label": "Reply expected right"},
    {"key": "consistency", "label": "Same answer every repeat"},
]


# ------------------------------------------------------------------------------------------------
# dataset
# ------------------------------------------------------------------------------------------------

def load_cases(path: Path = CASES) -> tuple[list[dict], str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["cases"], data["received"]


def parse_chars(values: list[str]) -> list[int | None]:
    """Cuts from the command line: a number of characters, or "full" (None) for the whole body."""
    out: list[int | None] = []
    for v in values:
        if v == "full":
            out.append(None)
        elif v.isdigit() and int(v) > 0:
            out.append(int(v))
        else:
            raise ValueError(f"a cut is a number of characters or 'full', not {v!r}")
    return out


def variant_name(chars: int | None) -> str:
    return "full" if chars is None else str(chars)


def body_limit(chars: int | None) -> int:
    """The cut a judge is given: it slices each body with it, so the whole body is a number past any end."""
    return WHOLE if chars is None else chars


def normalise(body: str) -> str:
    """What classify.llm_verdicts does to a body before cutting it."""
    return re.sub(r"\s+", " ", body)


def chars_sent(cases: list[dict], chars: int | None) -> float:
    """Characters of body the model sees per mail, on average, at this cut."""
    return round(sum(min(len(normalise(c["body"])), body_limit(chars)) for c in cases) / len(cases), 1)


def evidence_end(case: dict) -> int:
    """Character position where the deciding text ends, in the body the model is sent."""
    body = normalise(case["body"])
    i = body.find(normalise(case["evidence"]))
    return -1 if i < 0 else i + len(normalise(case["evidence"]))


def as_message(case: dict, received: str) -> dict:
    name, email = case["from"]
    return {"id": case["id"], "date": received, "from": {"name": name, "email": email}, "subject": case["subject"],
            "bodyText": case["body"], "bulk": case["bulk"]}


def accepts(gold, value) -> bool:
    return value in gold if isinstance(gold, list) else value == gold


# ------------------------------------------------------------------------------------------------
# scoring
# ------------------------------------------------------------------------------------------------

def event_key(ev) -> tuple | None:
    return None if not ev else (ev.get("date"), ev.get("time"))


def event_matches(gold_ev: dict, pred_ev: dict) -> bool:
    if pred_ev.get("date") != gold_ev["date"]:
        return False
    return gold_ev.get("time") is None or pred_ev.get("time") == gold_ev["time"]


def score_case(case: dict, verdict: dict | None) -> dict:
    """Which fields this verdict got right. None means the case wasn't scored on that field."""
    g = case["gold"]
    v = verdict or {}
    pred_ev = v.get("event")
    gold_ev = g.get("event")
    optional = g.get("event_optional", False)
    out = {
        "category": accepts(g["category"], v.get("category")),
        "job_status": accepts(g["jobStatus"], v.get("jobStatus", "none")),
        "urgent": None if g.get("urgent") is None else (("SUPER IMPORTANT" in (v.get("flags") or [])) == g["urgent"]),
        # replyExpected is True, False, or None when the model said neither, which counts as wrong
        "reply": None if g.get("replyExpected") is None else accepts(g["replyExpected"], v.get("replyExpected")),
        # recall: a required event was found with the right date (and time, when the gold has one)
        "event_found": None if (gold_ev is None or optional) else bool(pred_ev and event_matches(gold_ev, pred_ev)),
        # precision: an event the model produced is a right one. An optional entry with no gold date to check
        # it against is allowed, so it isn't scored either way
        "event_right": None if not pred_ev or (gold_ev is None and optional)
        else bool(gold_ev and event_matches(gold_ev, pred_ev)),
        "false_entry": bool(pred_ev and gold_ev is None and not optional),
        "answered": verdict is not None,
    }
    return out


def rate(values: list) -> float | None:
    vals = [x for x in values if x is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def reply_steady(ids: list[str], verdict_sets: list[dict]) -> float | None:
    """Share of these cases whose reply answer was the same in every repeat (None with a single repeat)."""
    if len(verdict_sets) < 2 or not ids:
        return None
    return rate([len({(vs.get(cid) or {}).get("replyExpected") for vs in verdict_sets}) == 1 for cid in ids])


RATES = {"category": "category", "job_status": "job_status", "urgent": "urgent", "reply": "reply",
         "event_recall": "event_found", "event_precision": "event_right"}  # a score, and score_case's field it rates
DECIDED = ("category", "jobStatus", "flags", "replyExpected", "event")  # what signature() keeps, in its order


def signature(verdict: dict | None) -> list | None:
    """What a verdict decided, without its wording: category, job status, flags, reply, and the entry's date
    and time. None when the mail got no answer."""
    if verdict is None:
        return None
    ev = event_key(verdict.get("event"))
    return [verdict.get(k) for k in DECIDED[:-1]] + [list(ev) if ev else None]


def answers(cases: list[dict], verdict_sets: list[dict]) -> dict:
    """{case id: what each repeat decided for it}, so two records can be compared case by case."""
    return {c["id"]: [signature(vs.get(c["id"])) for vs in verdict_sets] for c in cases}


def by_repeat(case_scores: list[list[dict]]) -> list[dict]:
    """Each repeat's own rates: how far one judge differs from itself between repeats."""
    return [{k: rate([s[f] for s in rep]) for k, f in RATES.items()} for rep in case_scores]


def aggregate(case_scores: list[list[dict]], verdict_sets: list[dict], cases: list[dict] | None = None) -> dict:
    """case_scores[repeat][case]; verdict_sets[repeat] = {case_id: verdict}."""
    flat = [s for rep in case_scores for s in rep]
    ids = list(verdict_sets[0]) if verdict_sets else []
    same = [len({json.dumps(signature(vs.get(cid))) for vs in verdict_sets}) == 1 for cid in ids]
    replied = [c["id"] for c in cases if c["gold"].get("replyExpected") is not None] if cases is not None else ids
    return {
        "reply_steady": reply_steady(replied, verdict_sets),
        **{k: rate([s[f] for s in flat]) for k, f in RATES.items()},
        "false_entries": sum(s["false_entry"] for s in flat),
        "unanswered": sum(not s["answered"] for s in flat),
        "consistency": rate(same) if len(verdict_sets) > 1 else None,
    }


def tag_scores(cases: list[dict], case_scores: list[list[dict]], verdict_sets: list[dict]) -> dict:
    """The reply score and its steadiness on each tagged group of cases (cases.json's tags)."""
    out = {}
    for tag in sorted({t for c in cases for t in c.get("tags", [])}):
        idx = [i for i, c in enumerate(cases) if tag in c.get("tags", [])]
        out[tag] = {"cases": len(idx), "reply": rate([rep[i]["reply"] for rep in case_scores for i in idx]),
                    "reply_steady": reply_steady([cases[i]["id"] for i in idx], verdict_sets)}
    return out


def per_case(cases: list[dict], case_scores: list[list[dict]], verdict_sets: list[dict]) -> dict:
    """How often each case was right on dates and on the reply across the repeats, and the mean certainty the
    model put on its entries for it: where a rate, or a calibration band, comes from."""
    out = {}
    for i, c in enumerate(cases):
        row = {k: rate([rep[i][f] for rep in case_scores]) for k, f in (("event_found", "event_found"),
                                                                         ("event_right", "event_right"),
                                                                         ("reply", "reply"))}
        certs = [float(ev["certainty"]) for vs in verdict_sets
                 if (ev := (vs.get(c["id"]) or {}).get("event")) and ev.get("certainty") is not None]
        row["certainty"] = round(sum(certs) / len(certs), 1) if certs else None
        row = {k: v for k, v in row.items() if v is not None}
        if row:
            out[c["id"]] = row
    return out


def calibration(cases: list[dict], verdict_sets: list[dict]) -> dict:
    """Is the certainty Haiku gives each date as often right as it says?

    Every calendar entry the model made that can be scored (as event_right is: a date on a case with a gold
    date, or an entry on a case that should have none) is a point: its certainty, and whether it was right.
    A missed date has no certainty, so it isn't here (that's recall). Gives a reliability table by certainty
    band, the Brier score (mean squared gap between certainty and outcome: 0 is perfect, 0.25 is what saying
    50 every time scores on a coin flip) and the expected calibration error (the gap between certainty and
    how often right, averaged over the bands, weighted by their size)."""
    points, unrated, seen = [], 0, set()
    for vs in verdict_sets:
        for c in cases:
            v = vs.get(c["id"])
            s = score_case(c, v)
            if s["event_right"] is None:
                continue
            cert = ((v or {}).get("event") or {}).get("certainty")
            if cert is None:
                unrated += 1
                continue
            points.append((float(cert), bool(s["event_right"])))
            seen.add(c["id"])
    out: dict = {"entries": len(points), "unrated": unrated, "cases": len(seen), "bands": []}
    if not points:
        return {**out, "brier": None, "ece": None, "certainty": None, "right": None}
    n = len(points)
    ece = 0.0
    for lo, hi in BANDS:
        inside = [(c, y) for c, y in points if lo <= c < hi]
        if not inside:
            continue
        cert = sum(c for c, _ in inside) / len(inside)
        right = sum(y for _, y in inside) / len(inside)
        ece += len(inside) / n * abs(right - cert / 100)
        out["bands"].append({"band": f"{lo}-{min(hi, 101) - 1}", "entries": len(inside),
                             "certainty": round(cert, 1), "right": round(right, 4)})
    return {**out, "brier": round(sum((c / 100 - y) ** 2 for c, y in points) / n, 4), "ece": round(ece, 4),
            "certainty": round(sum(c for c, _ in points) / n, 1), "right": round(sum(y for _, y in points) / n, 4)}


def misses(cases: list[dict], scores: list[dict], verdicts: dict) -> list[dict]:
    out = []
    for case, s in zip(cases, scores):
        wrong = [k for k in ("category", "job_status", "urgent", "reply", "event_found", "event_right")
                 if s[k] is False]
        if s["false_entry"]:
            wrong.append("false_entry")
        if not s["answered"]:
            wrong.append("no_answer")
        if wrong:
            out.append({"id": case["id"], "fields": wrong, "gold": case["gold"], "got": verdicts.get(case["id"])})
    return out


# ------------------------------------------------------------------------------------------------
# running the real classifier
# ------------------------------------------------------------------------------------------------

def comms_folder(holds: str) -> Path:
    raw = os.environ.get("EMAIL_DASHBOARD_DIR", "")
    if not raw or not (Path(raw) / holds).exists():
        raise RuntimeError(f"Set EMAIL_DASHBOARD_DIR to the Comms folder (it holds {holds}).")
    return Path(raw)


def find_bun() -> str:
    """Bun's executable: `bun` on PATH, or what QL_BUN names (where the `bun` on PATH is a shell script, which
    a process can't start)."""
    name = os.environ.get("QL_BUN") or "bun"
    found = shutil.which(name)
    if not found:
        raise RuntimeError(f"can't find Bun ({name}): put bun on PATH or set QL_BUN to its executable")
    return found


UNMETERED = {"calls": 1, "metered": False}


def gateway_use(stdout: str) -> dict:
    """What one Haiku call used, from what `omp auth-gateway stdio` printed for it: a line saying it's ready,
    then the answer, {"id", "status", "body"}. Its body.usage counts every token the model read, the cached
    ones included, and every token it wrote, its thinking included; there's no cost in it. A call with no
    answer, or one that isn't a 200, has no usage and is unmetered. A 200 without usage stops the eval."""
    try:
        answer = json.loads(stdout.splitlines()[-1])
    except (IndexError, json.JSONDecodeError):  # the call failed before the gateway answered: classify says why
        return UNMETERED
    if answer.get("status") != 200:
        return UNMETERED
    u = answer["body"]["usage"]
    return {"calls": 1, "metered": True, "input": u["prompt_tokens"],
            "cache_read": u["prompt_tokens_details"]["cached_tokens"], "output": u["completion_tokens"]}


class Meter:
    """Stands in for the subprocess module inside classify, to keep each Haiku call's token use.

    classify asks Haiku with one `omp auth-gateway stdio` request a batch (since Comms main e1519c1,
    2026-11-26). run() passes the call through untouched and reads the usage in the answer. Every call is
    counted, one that timed out as unmetered, so the record says where token use is missing."""

    def __init__(self, real=subprocess) -> None:
        self.real = real
        self.calls: list[dict] = []
        self.lock = threading.Lock()

    def __getattr__(self, name: str):  # everything but run() is the real module (TimeoutExpired and the rest)
        return getattr(self.real, name)

    def run(self, cmd, *args, **kwargs):
        use = UNMETERED
        try:
            proc = self.real.run(cmd, *args, **kwargs)
            use = gateway_use(proc.stdout)
            return proc
        finally:
            with self.lock:
                self.calls.append(use)

    def take(self) -> list[dict]:
        with self.lock:
            calls, self.calls = self.calls, []
        return calls


def token_use(calls: list[dict], mails: int) -> dict:
    """Per mail classified: the tokens the model read (the cached ones included) and the tokens it wrote. Each
    entry in `calls` is one or more model calls ("calls") with their usage together, or unmetered ones."""
    metered = [c for c in calls if c["metered"]]
    count = lambda entries: sum(c["calls"] for c in entries)
    read = sum(c["input"] for c in metered)
    per = lambda total: round(total / mails, 1) if mails and metered else None
    return {"calls": count(calls), "unmetered": count(calls) - count(metered),
            "input_per_mail": per(read),
            "input_per_call": round(read / count(metered)) if metered and count(metered) else None,
            "cache_read_share": round(sum(c["cache_read"] for c in metered) / max(1, read), 3) if metered else None,
            "output_per_mail": per(sum(c["output"] for c in metered))}


class PythonJudge:
    """`classify.llm_verdicts`, imported from the Comms folder: the judge production runs."""
    name, label = "python", "Python"
    through = "the dashboard's own classify.llm_verdicts"

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        if str(folder) not in sys.path:
            sys.path.insert(0, str(folder))
        self.classify = importlib.import_module("classify")
        self.production: int | None = self.classify.BODY_CHARS  # what the dashboard sends today, read before a cut replaces it
        self.meter = Meter(self.classify.subprocess)
        self.classify.subprocess = self.meter

    def verdicts(self, batch: list[dict], body_chars: int) -> dict:
        self.classify.BODY_CHARS = body_chars
        return self.classify.llm_verdicts(batch, MODEL, TIMEOUT)

    def instructions(self) -> str:
        return self.classify.INSTRUCTIONS

    def take_calls(self) -> list[dict]:
        return self.meter.take()

    def close(self) -> None:
        self.classify.subprocess, self.classify.BODY_CHARS = self.meter.real, self.production


class TypeScriptJudge:
    """`judge.ts` in the Comms folder, the port of classify.py's mail half: one `bun judge.ts verdicts` per
    batch, the batch in on stdin and the verdicts back on stdout, keyed by each mail's place in the batch (a
    mail Haiku didn't answer for has no key). Its last stderr line is `USAGE {json}`, what the batch used
    (calls, input, output, cacheRead: input is every token the model read, cacheRead how many of them came
    from the cache), which is kept as the batch's token use."""
    name, label = "typescript", "TypeScript"
    through = "the dashboard's judge.ts, the TypeScript port of classify.llm_verdicts"
    production: int | None = None  # production runs the Python judge, so no cut here is "what it sends today"

    def __init__(self, folder: Path, bun: str, run=subprocess.run) -> None:
        self.folder, self.bun, self.run = folder, bun, run
        self.calls: list[dict] = []
        self.lock = threading.Lock()

    def ask(self, mode: str, batch: list[dict], body_chars: int) -> tuple[str, str]:
        """judge.ts's stdout, and its stderr less a USAGE line, which comes back on its own ("" without one)."""
        proc = self.run([self.bun, "judge.ts", mode], cwd=self.folder, capture_output=True, text=True,
                        encoding="utf-8", timeout=TIMEOUT + 60,
                        input=json.dumps({"messages": batch, "model": MODEL, "timeoutSeconds": TIMEOUT,
                                          "bodyChars": body_chars}))
        if proc.returncode != 0:
            raise RuntimeError(f"bun judge.ts {mode} failed (exit {proc.returncode}): {proc.stderr.strip()[:500]}")
        lines = proc.stderr.strip().splitlines()
        usage = lines.pop()[len("USAGE "):] if lines and lines[-1].startswith("USAGE ") else ""
        if lines:  # a call that failed inside it is {} on stdout and the reason here
            print("judge.ts: " + "\n".join(lines), file=sys.stderr, flush=True)
        return proc.stdout, usage

    def verdicts(self, batch: list[dict], body_chars: int) -> dict:
        out, usage = self.ask("verdicts", batch, body_chars)
        if not usage:
            raise RuntimeError("bun judge.ts verdicts gave no USAGE line on stderr, so the batch can't be metered")
        u = json.loads(usage)
        with self.lock:
            self.calls.append({"calls": u["calls"], "metered": True, "input": u["input"],
                               "cache_read": u["cacheRead"], "output": u["output"]})
        return {int(i): v for i, v in json.loads(out).items()}

    def instructions(self) -> str:
        """Its prompt for no mail at all: the instructions, up to where the emails would start."""
        return self.ask("prompt", [], WHOLE)[0].strip()

    def take_calls(self) -> list[dict]:
        with self.lock:
            calls, self.calls = self.calls, []
        return calls

    def close(self) -> None:
        pass


def load_judge(name: str) -> PythonJudge | TypeScriptJudge:
    if name == "python":
        return PythonJudge(comms_folder("classify.py"))
    if name == "typescript":
        return TypeScriptJudge(comms_folder("judge.ts"), find_bun())
    raise ValueError(f"a judge is one of {', '.join(JUDGES)}, not {name!r}")


def classify_all(judge, cases: list[dict], received: str, body_chars: int, workers: int = 4) -> dict:
    """{case id: verdict or None}. Batches of 12 in parallel, exactly as production batches them."""
    msgs = [as_message(c, received) for c in cases]
    batches = [msgs[i:i + BATCH] for i in range(0, len(msgs), BATCH)]
    out: dict = {}
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        for batch, got in zip(batches, pool.map(lambda b: judge.verdicts(b, body_chars), batches)):
            for i, m in enumerate(batch):
                out[m["id"]] = got.get(i)
    return out


# ------------------------------------------------------------------------------------------------
# triage
# ------------------------------------------------------------------------------------------------

JUDGE_SCHEMA = {"type": "object", "required": ["verdicts"], "properties": {"verdicts": {"type": "array", "items": {
    "type": "object", "required": ["id", "kind", "reason"],
    "properties": {"id": {"type": "string"}, "kind": {"enum": ["prompt gap", "rubric gap", "product issue"]},
                   "reason": {"type": "string"}}}}}}

JUDGE_INSTRUCTION = """You are triaging misses from an eval of an email classifier. stdin has the classifier's
full instructions, then each missed case: the email, the gold label, what the classifier returned, and
which fields were wrong. For each miss, choose one kind:
- "prompt gap": the instructions don't say how to handle this case, so the model had to guess.
- "rubric gap": the gold label is wrong or arguable under the instructions as written.
- "product issue": the instructions cover it clearly and the classifier still got it wrong.
Give one plain sentence of reason that names the specific thing (no em dashes). Be strict: only call it a
rubric gap if a careful reader of the instructions could reasonably give the classifier's answer."""


def triage(judge, cases_by_id: dict, found: list[dict], body_chars: int, judge_model: str = "sonnet") -> list[dict]:
    sorted_out, for_judge = [], []
    for miss in found:
        case = cases_by_id[miss["id"]]
        end = evidence_end(case)
        if end > body_chars:
            sorted_out.append({**miss, "kind": "product issue", "by": "code",
                               "reason": f"The deciding text ends at character {end}, but the classifier only sends "
                                         f"the first {body_chars}, so the model never saw it."})
        else:
            for_judge.append(miss)
    if for_judge:
        context = "CLASSIFIER INSTRUCTIONS\n" + judge.instructions() + "\n\nMISSES\n" + json.dumps([
            {"id": m["id"], "subject": cases_by_id[m["id"]]["subject"], "from": cases_by_id[m["id"]]["from"],
             "bulk": cases_by_id[m["id"]]["bulk"], "body": cases_by_id[m["id"]]["body"],
             "received": "2026-10-02", "gold": m["gold"], "got": m["got"], "wrong_fields": m["fields"],
             "note": cases_by_id[m["id"]].get("note", "")} for m in for_judge], indent=1)
        try:
            reply = ask(JUDGE_INSTRUCTION, context, JUDGE_SCHEMA, model=judge_model)
            by_id = {v["id"]: v for v in reply.data["verdicts"]}
        except OmpError as e:
            by_id = {}
            print(f"judge skipped: {e}")
        for m in for_judge:
            v = by_id.get(m["id"])
            sorted_out.append({**m, "kind": v["kind"] if v else "unsorted", "by": "judge" if v else "",
                               "reason": v["reason"] if v else ""})
    return sorted_out


# ------------------------------------------------------------------------------------------------
# two records side by side
# ------------------------------------------------------------------------------------------------

def kept_apart(record: dict) -> None:
    """Refuses a record that can't be compared: its repeats have to be there one by one, and enough of them."""
    if (record.get("repeats", 0) < MIN_REPEATS
            or not all("by_repeat" in v and "answers" in v for v in record["variants"])):
        raise ValueError(f"a record is compared on its repeats, kept one by one: it needs {MIN_REPEATS} or more, "
                         "and a record made before the eval kept them has to be run again")


def repeat_spread(variant: dict, key: str) -> dict | None:
    """One score at one cut: over all its repeats together, and its lowest and highest single repeat."""
    vals = [r[key] for r in variant["by_repeat"] if r[key] is not None]
    return {"score": variant["scores"][key], "low": min(vals), "high": max(vals)} if vals else None


def chance(a: list[float], b: list[float]) -> float:
    """How often chance alone would put two judges this far apart on a score: of all the ways to deal these
    repeats' scores back out between the two, the share that leave their means at least as far apart as they
    are (an exact permutation test). 1.0 when any dealing does, small when only the judge explains the gap.
    Each judge's own spread can't excuse it: a judge that swings where the other holds steady is apart."""
    if math.comb(len(a) + len(b), len(a)) > 1_000_000:
        raise ValueError("too many repeats to deal out every way: 11 a side is the most")
    pool, total = a + b, sum(a) + sum(b)
    seen = abs(sum(a) / len(a) - sum(b) / len(b)) - 1e-12
    dealt = [abs(sum(hand) / len(a) - (total - sum(hand)) / len(b)) >= seen for hand in combinations(pool, len(a))]
    return round(sum(dealt) / len(dealt), 4)


def differing(this: dict, that: dict) -> list[dict]:
    """Case by case, where two judges' answers differ in how often each was given across the repeats, the
    furthest apart first. `apart` is the share of its repeats a judge would have to answer otherwise to match
    the other: 1.0 when the two never gave one answer in common. A repeat with no answer is left out (the
    scores count those). Nothing here is a verdict: a case that flickers under one judge flickers here too."""
    out = []
    for cid, mine in this.items():
        a, b = [x for x in mine if x is not None], [x for x in that[cid] if x is not None]
        if not a or not b:
            continue
        for i, field in enumerate(DECIDED):
            said_a, said_b = Counter(json.dumps(x[i]) for x in a), Counter(json.dumps(x[i]) for x in b)
            apart = sum(abs(said_a[s] / len(a) - said_b[s] / len(b)) for s in said_a | said_b) / 2
            if apart > 1e-9:
                tally = lambda said: [{"said": json.loads(s), "repeats": n} for s, n in sorted(said.items())]
                out.append({"id": cid, "field": field, "apart": round(apart, 2), "this": tally(said_a),
                            "that": tally(said_b)})
    return sorted(out, key=lambda d: (-d["apart"], d["id"], d["field"]))


def agreement(this: dict, that: dict) -> dict:
    """Do two records' judges score the same, within the noise between repeats?

    At each cut both records ran, each score is set beside the other's with the spread of its repeats and the
    chance of a gap that wide (`chance`). A score is within the noise unless chance would make its gap less
    than once in twenty. `differing` is the look underneath, case by case, at what the rates add up from."""
    kept_apart(this)
    kept_apart(that)
    theirs = {v["name"]: v for v in that["variants"]}
    cuts = []
    for mine in this["variants"]:
        other = theirs.get(mine["name"])
        if other is None:
            continue
        if set(mine["answers"]) != set(other["answers"]):
            raise ValueError(f"the two records ran different cases at {mine['name']}")
        rows = []
        for key in RATES:
            a, b = repeat_spread(mine, key), repeat_spread(other, key)
            if a is None or b is None:
                continue
            odds = chance(*([r[key] for r in v["by_repeat"] if r[key] is not None] for v in (mine, other)))
            rows.append({"key": key, "this": a, "that": b, "gap": round(abs(a["score"] - b["score"]), 4),
                         "chance": odds, "within": odds >= RARE})
        cuts.append({"name": mine["name"], "scores": rows,
                     "counts": {k: {"this": mine["scores"][k], "that": other["scores"][k]}
                                for k in ("false_entries", "unanswered")},
                     "differing": differing(mine["answers"], other["answers"])})
    if not cuts:
        raise ValueError("the two records share no cut")
    side = lambda r: {"judge": r["judge"], "classifier": r["classifier"]["commit"], "repeats": r["repeats"]}
    return {"this": side(this), "that": side(that), "cuts": cuts,
            "within_noise": all(row["within"] for c in cuts for row in c["scores"])}


def describe_agreement(found: dict) -> str:
    said = lambda tally: ", ".join(f"{json.dumps(t['said'])} x{t['repeats']}" for t in tally)
    lines = ["{judge} at {classifier}, {repeats} repeats".format(**found["this"]) + " beside "
             + "{judge} at {classifier}, {repeats} repeats".format(**found["that"]) + ": "
             + ("every score within the noise between repeats" if found["within_noise"]
                else "some scores further apart than the noise between repeats")]
    for cut in found["cuts"]:
        for r in cut["scores"]:
            a, b = r["this"], r["that"]
            lines.append(f"{cut['name']:>5} {r['key']:<16} {a['score']} ({a['low']} to {a['high']}) beside "
                         f"{b['score']} ({b['low']} to {b['high']}): gap {r['gap']}, chance {r['chance']}, "
                         + ("within" if r["within"] else "APART"))
        for k, n in cut["counts"].items():
            lines.append(f"{cut['name']:>5} {k:<16} {n['this']} beside {n['that']}")
        for d in cut["differing"]:
            if d["apart"] >= 0.5:  # the rest are in agreement()'s own answer
                lines.append(f"{cut['name']:>5} {d['id']} {d['field']}, {d['apart']} apart: {said(d['this'])} "
                             f"beside {said(d['that'])}")
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------

def classifier_commit(folder: Path) -> str:
    """The classifier's commit, so a record says which classify.py or judge.ts it measured."""
    out = subprocess.run(["git", "-C", str(folder), "rev-parse", "--short", "HEAD"],
                         capture_output=True, text=True, timeout=10)
    if out.returncode != 0:
        raise RuntimeError(f"can't read the classifier's commit: {out.stderr.strip()}")
    return out.stdout.strip()


def cut_words(chars: int | None) -> str:
    return "the whole body" if chars is None else f"the first {chars:,} characters"


def summary_text(cases: int, repeats: int, cuts: list[int | None], through: str, production: int | None) -> str:
    """The record's one-paragraph summary: what ran, through which judge, and which cut is compared with which
    on the page. `production` is the cut the dashboard sends today, when this judge is the one it runs."""
    numbers = [f"{c:,}" for c in cuts if c is not None]
    listed = (", ".join(numbers[:-1]) + " and " + numbers[-1] if len(numbers) > 1 else "".join(numbers))
    if listed:
        listed = f"the first {listed} characters" + (" and the whole body" if None in cuts else "")
    else:
        listed = "the whole body"
    base, cand = cuts[0], cuts[-1]
    text = (f"{cases} made-up emails, each classified {repeats} times at each cut ({listed}) by Claude Haiku "
            f"through {through}. Before: {cut_words(base)} of each body"
            + (", as the dashboard sends today" if base is not None and base == production else "") + ".")
    return text + (f" After: {cut_words(cand)}." if len(cuts) > 1 else "")


def describe(r: dict) -> str:
    s, t, cal = r["scores"], r["tokens"], r["calibration"]
    return (f"{r['name']:>5}: dates caught {s['event_recall']}, entries right {s['event_precision']}, "
            f"false entries {s['false_entries']}, reply {s['reply']} (steady {s['reply_steady']}), "
            f"input/mail {t['input_per_mail']}, brier {cal['brier']}")


def record_path(stamp: str, judge: str, experiment: str) -> Path:
    """Where a record goes. Only the production judge's own run is the page's: another judge's, or an
    experiment's, is kept beside it."""
    name = "-".join(["email", *([judge] if judge != PRODUCTION_JUDGE else []), *([experiment] if experiment else [])])
    return (EVALS if name == "email" else EXPERIMENTS) / f"{stamp}-{name}.json"


def main(repeats: int, chars: list[int | None], experiment: str = "", judge: str = PRODUCTION_JUDGE) -> int:
    if experiment and not re.fullmatch(r"[a-z0-9][a-z0-9-]*", experiment):
        raise ValueError(f"an experiment's name is lowercase words joined by hyphens, not {experiment!r}")
    find_omp()  # what sorts the misses runs on it: without it, stop before the first Haiku call, not after the last
    cases, received = load_cases()
    cases_by_id = {c["id"]: c for c in cases}
    judge = load_judge(judge)
    commit = classifier_commit(judge.folder)
    results = []
    try:
        for cut in chars:
            limit = body_limit(cut)
            verdict_sets = [classify_all(judge, cases, received, limit) for _ in range(repeats)]
            calls = judge.take_calls()
            scores = [[score_case(c, vs.get(c["id"])) for c in cases] for vs in verdict_sets]
            first_misses = misses(cases, scores[0], verdict_sets[0])
            results.append({"name": variant_name(cut), "body_chars": cut, "chars_sent": chars_sent(cases, cut),
                            "scores": aggregate(scores, verdict_sets, cases),
                            "by_repeat": by_repeat(scores),
                            "tags": tag_scores(cases, scores, verdict_sets),
                            "tokens": token_use(calls, len(cases) * repeats),
                            "calibration": calibration(cases, verdict_sets),
                            "per_case": per_case(cases, scores, verdict_sets),
                            "answers": answers(cases, verdict_sets),
                            "misses": triage(judge, cases_by_id, first_misses, limit)})
            print(describe(results[-1]), flush=True)
    finally:
        judge.close()
    base, cand = results[0], results[-1]
    groups: dict[str, list[str]] = {}
    for m in base["misses"] + ([] if cand is base else cand["misses"]):
        tag = "before" if m in base["misses"] else "after"
        groups.setdefault(m["kind"], []).append(f"{m['id']} ({tag}): {m['reason']}")
    now = datetime.now(timezone.utc)
    record = {
        "generated": now.isoformat(timespec="seconds"),
        "title": (f"Email triage experiment: {experiment}" if experiment
                  else "Email triage: how much of each body to send" if judge.name == PRODUCTION_JUDGE
                  else f"Email triage: the {judge.label} judge"),
        "summary": summary_text(len(cases), repeats, chars, judge.through, judge.production),
        "legend": (f"Calendar entries that shouldn't exist: {base['scores']['false_entries']} before, "
                   f"{cand['scores']['false_entries']} after (across all repeats). Rates count only the cases where "
                   "a field applies: dates caught is over emails that need a calendar entry."),
        "experiment": experiment or None, "judge": judge.name, "classifier": {"commit": commit},
        "baseline": base["name"], "candidate": cand["name"], "model": MODEL, "repeats": repeats,
        "cases": len(cases), "metrics": METRICS,
        "variants": [{k: r[k] for k in ("name", "body_chars", "chars_sent", "scores", "by_repeat", "tags", "tokens",
                                         "calibration", "per_case", "answers")} for r in results],
        "triage": [{"kind": k, "text": t} for k in ("product issue", "prompt gap", "rubric gap", "unsorted")
                   for t in groups.get(k, [])],
        "misses": {r["name"]: r["misses"] for r in results},
    }
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    out = record_path(stamp, judge.name, experiment)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"recorded {out.relative_to(ROOT).as_posix()}")
    return 0
