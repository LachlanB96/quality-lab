"""`ql status`: the lab's state the dashboard draws, from small hand-made labs."""
import json
import subprocess
import sys

import pytest

from qualitylab import status

pytestmark = [pytest.mark.unit, pytest.mark.area("report")]


def run(target, started, tests):
    return {"schema": 1, "id": f"{target}-{started}", "target": target, "started": started, "wall": 10.0, "workers": 4,
            "label": "manual", "tests": [{"id": i, "outcome": o, "duration": 0.1, "message": m} for i, o, m in tests]}


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def lab(tmp_path):
    runs = tmp_path / "history" / "runs"
    write(runs / "1-local.json", run("local", "2026-11-01T00:00:00+00:00", [("a", "failed", "old failure")]))
    write(runs / "2-live.json", run("live", "2026-11-02T00:00:00+00:00", [("a", "passed", "")]))
    write(runs / "3-local.json", run("local", "2026-11-03T00:00:00+00:00",
                                     [("a", "passed", ""), ("b", "failed", "boom"), ("c", "xpassed", "BUG-001: fixed?"),
                                      ("d", "xfailed", "BUG-002: pinned")]))
    write(tmp_path / "findings.json", {"findings": [{"id": "BUG-002", "title": "t", "severity": "low", "area": "x", "found": "2026-10-01"}]})
    write(tmp_path / "suggestions.json", {"suggestions": [{"id": "S-1", "status": "open", "title": "keep"},
                                                          {"id": "S-2", "status": "accepted", "title": "decided"}]})
    return tmp_path


def test_the_latest_run_of_each_target_names_what_failed_in_it(lab):
    s = status.status(lab)
    local = s["latest"]["local"]
    assert local["started"] == "2026-11-03T00:00:00+00:00", "the newest local run, not the older one that failed 'a'"
    assert local["failing"] == [{"id": "b", "msg": "boom"}, {"id": "c", "msg": "BUG-001: fixed?"}], \
        "a known bug that now passes fails the run until its marker comes off"
    assert s["latest"]["live"]["failing"] == []
    assert [r["started"][:10] for r in s["runs"]] == ["2026-11-03", "2026-11-02", "2026-11-01"], "newest first"


def test_only_open_suggestions_wait_and_a_pinned_finding_is_open(lab):
    s = status.status(lab)
    assert [g["id"] for g in s["suggestions"]["open"]] == ["S-1"] and s["suggestions"]["decided"] == 1
    assert [(f["id"], f["status"]) for f in s["findings"]] == [("BUG-002", "open")]
    assert s["analysis"] is None and s["eval"] is None


def test_ql_status_prints_it_as_json(lab):
    out = subprocess.run([sys.executable, "-m", "qualitylab.cli", "status", "--root", str(lab)],
                         capture_output=True, text=True, encoding="utf-8", check=True).stdout
    assert json.loads(out)["run_count"] == 3
