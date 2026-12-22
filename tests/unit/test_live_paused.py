"""While the demo is offline there's no live target: pytest refuses it before a test runs, and ql nightly leaves it out."""
import subprocess
import sys
from pathlib import Path

import pytest

from qualitylab import cli
from qualitylab.spirescape import server as srv

pytestmark = [pytest.mark.unit, pytest.mark.area("client")]


@pytest.mark.skipif(not srv.LIVE_PAUSED, reason="the demo is up, so --target live would play it")
def test_the_live_target_is_refused_in_one_line_and_leaves_no_record(tmp_path):
    out = tmp_path / "run.json"
    r = subprocess.run([sys.executable, "-m", "pytest", "tests/spirescape", "--target", "live", f"--ql-out={out}"],
                       cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=120)
    assert r.returncode == pytest.ExitCode.USAGE_ERROR, r.stdout + r.stderr
    assert f"offline since {srv.LIVE_PAUSED}" in r.stderr and "Traceback" not in r.stderr
    assert not out.exists(), "a run with nothing to play would go on the page as every live test failing"


@pytest.mark.parametrize("paused, played", [("2026-12-14", ["local"]), ("", ["local", "live"])], ids=["offline", "up"])
def test_ql_nightly_plays_the_live_demo_only_while_there_is_one(monkeypatch, paused, played):
    ran = []
    monkeypatch.setattr(srv, "LIVE_PAUSED", paused)
    monkeypatch.setattr(cli, "cmd_run", lambda args: ran.append(args.target) or 0)
    monkeypatch.setattr(cli, "cmd_build", lambda args: 0)
    assert cli.main(["nightly", "--no-eval", "--no-ai"]) == 0
    assert ran == played
