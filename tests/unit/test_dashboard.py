"""The dashboard (dashboard/, TypeScript): its shared check, tsc, the contract's implements check and its own test
under bun test, so the project's one check covers it. The dashboard is the owner's PC's alone: it builds on the
megaproject this repo sits in, so a clone anywhere else (CI) skips it."""
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.area("report")]

REPO = Path(__file__).resolve().parents[2]


def shared_check() -> Path | None:
    """The megaproject's check.cts, in the first folder above this repo that has its shared TypeScript."""
    return next((p / ".typescript" / "check.cts" for p in REPO.parents if (p / ".typescript" / "check.cts").is_file()), None)


@pytest.mark.skipif(shared_check() is None, reason="not inside the megaproject: the dashboard is the owner's PC's alone")
def test_the_dashboard_passes_its_check():
    node = shutil.which("node")
    assert node, "node runs check.cts, which then runs tsc and bun test on the megaproject's pinned Bun"
    r = subprocess.run([node, str(shared_check()), "dashboard/quality-lab-dashboard.test.ts"], cwd=REPO,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    assert r.returncode == 0, (r.stdout + r.stderr)[-4000:]
