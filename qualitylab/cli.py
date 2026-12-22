"""`ql`: run the suite into history, then analyse, evaluate and build the report.

    ql run --target local|live [--workers 4] [--label why]   one recorded run
    ql build [--out build/]                                   the report page from history
    ql analyse                                                Claude reviews the latest runs (see analyst.py)
    ql eval email [--judge python|typescript] [--chars 600 full] [--repeats 2] [--experiment name]
                                                              the email-triage evals, one per judge (see evals/)
    ql agree <record> <record>                                two eval records side by side: do their judges agree?
    ql review <test-id-substring> --status reviewed|rewritten [--note ...]
    ql suggestion <id> --status accepted|rejected|done [--note ...]
    ql nightly                                                run local, and live while the demo is up, then eval, analyse, build
    ql pull [--since YYYY-MM-DD] [--limit 40]                 CI's live run records (its live-run artifacts) into history/runs
    ql status [--root DIR]                                    the lab's state as JSON, which its dashboard draws
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HISTORY = ROOT / "history"
RUNS = HISTORY / "runs"


def cmd_run(args: argparse.Namespace) -> int:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = RUNS / f"{stamp}-{args.target}.json"
    paths = ["tests"] if args.target == "local" else ["tests/spirescape"]
    cmd = [sys.executable, "-m", "pytest", *paths, "--target", args.target, "-q",
           "-W", "ignore::DeprecationWarning", f"--ql-out={out}", f"--ql-label={args.label}"]
    if args.workers > 1:
        cmd += ["-n", str(args.workers), "--dist", "loadgroup"]
    cmd += [a for i, a in enumerate(args.pytest_args) if not (i == 0 and a == "--")]
    print("$ " + " ".join(cmd[2:]))
    code = subprocess.call(cmd, cwd=ROOT)
    if out.exists():
        run = json.loads(out.read_text(encoding="utf-8"))
        print(f"recorded {out.relative_to(ROOT)}: {run['counts']} in {run['wall']}s")
    return code


def cmd_build(args: argparse.Namespace) -> int:
    from .report import build
    path = build.build(Path(args.out))
    print(f"built {path}")
    return 0


def cmd_analyse(args: argparse.Namespace) -> int:
    from . import analyst
    return analyst.main(model=args.model)


def cmd_eval(args: argparse.Namespace) -> int:
    from .evals import email_triage
    return email_triage.main(repeats=args.repeats, chars=email_triage.parse_chars(args.chars),
                             experiment=args.experiment, judge=args.judge)


def cmd_agree(args: argparse.Namespace) -> int:
    """Two eval records side by side: each score with the spread of its repeats and the chance of a gap that
    wide, then the cases the two answered most differently. Reads the records and asks nothing."""
    from .evals import email_triage
    this, that = (json.loads(Path(p).read_text(encoding="utf-8")) for p in (args.this, args.that))
    print(email_triage.describe_agreement(email_triage.agreement(this, that)))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from . import status
    sys.stdout.write(json.dumps(status.status(Path(args.root))) + "\n")   # ASCII escapes: no console code page can break it
    return 0


def _edit_json(path: Path, update) -> None:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    update(data)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def cmd_review(args: argparse.Namespace) -> int:
    """Record that the owner reviewed (or rewrote) tests whose id contains a substring."""
    from . import history
    runs = history.load_runs(RUNS)
    ids = sorted({t["id"] for r in runs for t in r["tests"] if args.match in t["id"]})
    if not ids:
        print(f"no recorded test matches {args.match!r}")
        return 1
    today = datetime.now().strftime("%Y-%m-%d")

    def upd(data: dict) -> None:
        for i in ids:
            data[i] = {"status": args.status, "date": today, **({"note": args.note} if args.note else {})}
    _edit_json(ROOT / "review.json", upd)
    print(f"{args.status}: {len(ids)} test(s)")
    return 0


def cmd_suggestion(args: argparse.Namespace) -> int:
    path = ROOT / "suggestions.json"
    found = False

    def upd(data: dict) -> None:
        nonlocal found
        for s in data.get("suggestions", []):
            if s["id"] == args.id:
                s["status"], s["decided"] = args.status, datetime.now().strftime("%Y-%m-%d")
                if args.note:
                    s["note"] = args.note
                found = True
    _edit_json(path, upd)
    print(f"{args.id}: {args.status}" if found else f"no suggestion {args.id}")
    return 0 if found else 1


def cmd_pull(args: argparse.Namespace) -> int:
    """CI's run records into history/runs: the live-run artifact of each finished Tests run on GitHub.

    CI can't commit to main, so this is how a night's record reaches the page: `ql pull`, then `ql build`. A
    record history/runs already has is left as it is. Needs gh, logged in."""
    from . import pull
    added, unheard = pull.merge(RUNS, pull.fetch(args.repo, limit=args.limit, since=args.since))
    for name in added:
        print(f"  {name}")
    print(f"pulled {len(added)} new record(s) into {RUNS.relative_to(ROOT).as_posix()}")
    if unheard:
        print(f"left out {len(unheard)} that never heard from the demo: {', '.join(unheard)}")
    return 0


def cmd_nightly(args: argparse.Namespace) -> int:
    from .spirescape import server as srv
    targets = ["local"] if srv.LIVE_PAUSED else ["local", "live"]
    if srv.LIVE_PAUSED:
        print(f"no live run: the demo has been offline since {srv.LIVE_PAUSED}")
    codes = [cmd_run(argparse.Namespace(target=t, workers=4, label="nightly", pytest_args=[])) for t in targets]
    if not args.no_eval:
        codes.append(cmd_eval(argparse.Namespace(repeats=2, chars=["600", "full"], experiment="", judge="python")))
    if not args.no_ai:
        codes.append(cmd_analyse(argparse.Namespace(model="sonnet")))
    codes.append(cmd_build(argparse.Namespace(out=str(ROOT / "build"))))
    return max(codes)


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("PYTHONUTF8", "1")
    p = argparse.ArgumentParser(prog="ql", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="one recorded test run")
    r.add_argument("--target", choices=("local", "live"), default="local")
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--label", default="manual")
    r.add_argument("pytest_args", nargs=argparse.REMAINDER)
    r.set_defaults(fn=cmd_run)

    st = sub.add_parser("status", help="the lab's state as JSON, which its dashboard draws")
    st.add_argument("--root", default=str(ROOT), help="the lab to read (its history, findings and decisions)")
    st.set_defaults(fn=cmd_status)

    b = sub.add_parser("build", help="build the report page")
    b.add_argument("--out", default=str(ROOT / "build"))
    b.set_defaults(fn=cmd_build)

    a = sub.add_parser("analyse", help="Claude's overview and suggestions for the latest runs")
    a.add_argument("--model", default="sonnet")
    a.set_defaults(fn=cmd_analyse)

    e = sub.add_parser("eval", help="AI evals")
    e.add_argument("suite", choices=("email",))
    e.add_argument("--repeats", type=int, default=2)
    e.add_argument("--chars", nargs="+", default=["600", "full"],
                   help="the cuts to compare, the first against the last: characters of each body, or full")
    e.add_argument("--experiment", default="",
                   help="names a run that isn't the production classifier's record (a branch of classify.py, say): "
                        "it's kept in history/evals/experiments, off the page")
    e.add_argument("--judge", choices=("python", "typescript"), default="python",
                   help="which of the dashboard's judges to run: python is classify.llm_verdicts, which production "
                        "runs; typescript is judge.ts, its port (needs Bun), recorded off the page")
    e.set_defaults(fn=cmd_eval)

    ag = sub.add_parser("agree", help="two eval records side by side: do their judges score the same?")
    ag.add_argument("this")
    ag.add_argument("that")
    ag.set_defaults(fn=cmd_agree)

    rv = sub.add_parser("review", help="mark tests as reviewed by the owner")
    rv.add_argument("match")
    rv.add_argument("--status", choices=("reviewed", "rewritten"), default="reviewed")
    rv.add_argument("--note", default="")
    rv.set_defaults(fn=cmd_review)

    sg = sub.add_parser("suggestion", help="decide on an AI suggestion")
    sg.add_argument("id")
    sg.add_argument("--status", choices=("accepted", "rejected", "done", "open"), required=True)
    sg.add_argument("--note", default="")
    sg.set_defaults(fn=cmd_suggestion)

    pl = sub.add_parser("pull", help="CI's live run records from GitHub into history/runs")
    pl.add_argument("--repo", default="LachlanB96/quality-lab")
    pl.add_argument("--limit", type=int, default=40, help="how many finished Tests runs to look at (default 40)")
    pl.add_argument("--since", default="", help="only runs from this date on (YYYY-MM-DD)")
    pl.set_defaults(fn=cmd_pull)

    n = sub.add_parser("nightly", help="run everything and rebuild the page")
    n.add_argument("--no-ai", action="store_true")
    n.add_argument("--no-eval", action="store_true")
    n.set_defaults(fn=cmd_nightly)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
