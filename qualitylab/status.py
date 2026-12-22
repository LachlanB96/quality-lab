"""The lab's state for its dashboard (`ql status --json`): the same numbers the report page shows, shaped from
report.build.collect, so the dashboard counts nothing a second time.

What it holds: since when the live demo has been offline ("" while it's up), the latest recorded run of each target
with the tests that failed in it, the last runs in short, the findings with their status, flaky tests, the AI
review's headline and the suggestions still open, the newest eval record's scores, and how many tests the owner has
reviewed.
"""
from __future__ import annotations

from pathlib import Path

from . import history as h
from .report import build

RECENT_RUNS = 15


def latest_target(shaped: dict) -> dict:
    return {**shaped["summary"], "label": shaped["label"], "workers": shaped["workers"],
            "failing": [{"id": t["id"], "msg": t.get("msg", "")} for t in shaped["tests"] if t["cls"] in (h.FAIL, h.FIXED)]}


def status(root: Path = build.ROOT) -> dict:
    data = build.collect(root)
    evals = sorted((root / "history" / "evals").glob("*.json"))
    analysis = data["analysis"]
    suggestions = data["suggestions"]
    record = data["evals"]
    return {
        "generated": data["generated"],
        "demo_paused": data["demo_paused"],
        "latest": {t: latest_target(shaped) for t, shaped in data["targets"].items()},
        "runs": list(reversed(data["runs"][-RECENT_RUNS:])),
        "run_count": len(data["runs"]),
        "findings": [{k: f.get(k) for k in ("id", "title", "severity", "area", "status", "found", "fixed", "seen")}
                     for f in data["findings"]],
        "flaky": data["flaky"],
        "analysis": {"generated": analysis["generated"], "model": analysis.get("model", ""),
                     "headline": analysis["overview"]["headline"]} if analysis else None,
        "suggestions": {"open": [{k: s.get(k) for k in ("id", "title", "kind", "effort", "proposed")}
                                 for s in suggestions if s.get("status") == "open"],
                        "decided": sum(1 for s in suggestions if s.get("status") != "open")},
        "eval": {"record": evals[-1].stem, "title": record.get("title"), "repeats": record.get("repeats"),
                 "cases": record.get("cases"), "metrics": record.get("metrics") or [],
                 "variants": [{"name": v["name"], "scores": v["scores"]} for v in record["variants"]]} if record else None,
        "review": {k: data["review"][k] for k in ("total", "reviewed", "rewritten")},
    }
