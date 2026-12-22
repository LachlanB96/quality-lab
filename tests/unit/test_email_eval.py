"""The email-triage eval's scoring, and the dataset itself. Bad gold labels make every score meaningless,
so the data gets tests too."""
import re
from datetime import date

import pytest

from qualitylab.evals import email_triage as et

pytestmark = [pytest.mark.unit, pytest.mark.area("evals")]

CASES, RECEIVED = et.load_cases()
CATEGORIES = {"Security", "Work", "Finance", "Releases", "Marketing", "Personal"}
STATUSES = {"rejected", "interview", "screening", "offer", "acknowledged", "none"}


def as_list(x):
    return x if isinstance(x, list) else [x]


# ---------- the dataset ----------

def test_case_ids_are_unique():
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_gold_labels_use_the_classifiers_vocabulary(case):
    g = case["gold"]
    assert set(as_list(g["category"])) <= CATEGORIES
    assert set(as_list(g["jobStatus"])) <= STATUSES
    assert g.get("urgent") in (True, False, None)
    assert g["replyExpected"] in (True, False), "every case says whether the sender is waiting on a reply"
    if g.get("event"):
        date.fromisoformat(g["event"]["date"])
        assert g["event"]["time"] is None or re.fullmatch(r"\d{2}:\d{2}", g["event"]["time"])


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_evidence_is_in_the_body(case):
    assert et.evidence_end(case) > 0, "the evidence text must appear in the body, or truncation can't be judged"


LONG = {  # where each long case's deciding text ends: (past, up to), so each length in a sweep has its cases
    "work-screen-ats-long": (600, 1000), "work-reject-long": (600, 1000), "work-invite-ats-relative": (600, 1000),
    "work-invite-ats-long": (1000, 1500), "work-invite-teams": (1000, 1500),
    "work-panel-interview": (1500, 2000), "work-recruiter-long": (1500, 2000),
    "work-assessment-day": (2000, 3000),
    "work-final-onsite": (3000, 4000),
    "work-confirmed-zoom": (4000, None),
}


@pytest.mark.parametrize("cid", sorted(LONG))
def test_the_long_cases_put_their_deciding_text_in_their_band(cid):
    """These exist to test each cut. If an edit moves the deciding text out of its band, the sweep stops
    telling those two cuts apart."""
    lo, hi = LONG[cid]
    end = et.evidence_end(next(c for c in CASES if c["id"] == cid))
    assert end > lo and (hi is None or end <= hi), end


def test_every_band_of_a_sweep_has_a_date_to_find():
    """A cut can only beat the one below it on dates if some date ends between them."""
    dated = [et.evidence_end(c) for c in CASES
             if c["gold"].get("event") and not c["gold"].get("event_optional") and c["id"] in LONG]
    for lo, hi in ((600, 1000), (1000, 1500), (1500, 2000), (2000, 3000), (3000, 4000), (4000, None)):
        assert any(e > lo and (hi is None or e <= hi) for e in dated), (lo, hi)


TAGS = {"confirm-by-reply": True, "automated-no-reply": False}


@pytest.mark.parametrize("case", [c for c in CASES if c.get("tags")], ids=lambda c: c["id"])
def test_a_tag_agrees_with_the_reply_gold(case):
    """confirm-by-reply cases expect a reply and automated-no-reply ones don't: the tag's score means that."""
    for tag in case["tags"]:
        assert tag in TAGS, f"unknown tag {tag}"
        assert case["gold"]["replyExpected"] is TAGS[tag]


def test_each_reply_group_has_several_cases():
    """One case per group can't show that a prompt line steadies the answer."""
    for tag in TAGS:
        assert sum(tag in c.get("tags", []) for c in CASES) >= 3, tag


def test_the_inbox_is_fictional():
    """Every address is on a reserved example domain, so no real person or company is in the data."""
    for c in CASES:
        assert re.search(r"@[\w.-]*example\.(com|org|net)(\.au)?$", c["from"][1]), c["from"][1]


# ---------- scoring ----------

INTERVIEW = {"id": "x", "evidence": "", "body": "", "gold": {"category": "Work", "jobStatus": "interview", "urgent": True,
                                                             "replyExpected": True,
                                                             "event": {"date": "2026-10-13", "time": "11:00"}}}


def verdict(**kw):
    base = {"category": "Work", "jobStatus": "interview", "flags": ["SUPER IMPORTANT"], "replyExpected": True,
            "event": {"date": "2026-10-13", "time": "11:00"}}
    return {**base, **kw}


def test_a_perfect_verdict_scores_everything():
    s = et.score_case(INTERVIEW, verdict())
    assert (s["category"], s["job_status"], s["urgent"], s["reply"], s["event_found"], s["event_right"],
            s["false_entry"]) == (True, True, True, True, True, True, False)


def test_the_wrong_reply_answer_is_a_miss():
    s = et.score_case(INTERVIEW, verdict(replyExpected=False))
    assert s["reply"] is False
    assert et.misses([INTERVIEW], [s], {"x": verdict(replyExpected=False)})[0]["fields"] == ["reply"]


def test_a_reply_the_model_left_open_counts_as_wrong():
    """llm_verdicts gives None when the model said neither yes nor no. That's a miss, not a skip."""
    assert et.score_case(INTERVIEW, verdict(replyExpected=None))["reply"] is False
    assert et.score_case(INTERVIEW, {k: v for k, v in verdict().items() if k != "replyExpected"})["reply"] is False


def test_a_case_without_a_reply_gold_is_not_scored_on_it():
    case = {**INTERVIEW, "gold": {k: v for k, v in INTERVIEW["gold"].items() if k != "replyExpected"}}
    assert et.score_case(case, verdict(replyExpected=False))["reply"] is None


def test_the_reply_rate_is_over_the_cases_that_have_one():
    a = {"x": verdict(), "y": verdict(replyExpected=False)}
    scores = [[et.score_case(INTERVIEW, v) for v in a.values()]]
    assert et.aggregate(scores, [a])["reply"] == 0.5


def test_a_missed_date_hurts_recall_not_precision():
    s = et.score_case(INTERVIEW, verdict(event=None))
    assert (s["event_found"], s["event_right"]) == (False, None)


def test_the_wrong_time_is_a_wrong_entry():
    s = et.score_case(INTERVIEW, verdict(event={"date": "2026-10-13", "time": "10:00"}))
    assert (s["event_found"], s["event_right"]) == (False, False)


def test_an_entry_where_none_belongs_is_a_false_entry():
    case = {**INTERVIEW, "gold": {**INTERVIEW["gold"], "event": None}}
    s = et.score_case(case, verdict())
    assert (s["event_right"], s["false_entry"]) == (False, True)


def test_optional_events_are_neither_required_nor_penalised():
    case = {**INTERVIEW, "gold": {**INTERVIEW["gold"], "event_optional": True}}
    assert et.score_case(case, verdict(event=None))["event_found"] is None
    assert et.score_case(case, verdict())["event_right"] is True


def test_an_optional_entry_with_no_gold_date_counts_neither_way():
    """fin-overdue: 'pay today' may get an entry, and there's no date to hold it to, so it isn't a wrong one."""
    case = {**INTERVIEW, "gold": {**INTERVIEW["gold"], "event": None, "event_optional": True}}
    s = et.score_case(case, verdict())
    assert (s["event_found"], s["event_right"], s["false_entry"]) == (None, None, False)


def test_an_optional_entry_on_the_wrong_date_is_still_wrong():
    case = {**INTERVIEW, "gold": {**INTERVIEW["gold"], "event_optional": True}}
    assert et.score_case(case, verdict(event={"date": "2026-10-14", "time": "11:00"}))["event_right"] is False


def test_a_list_of_gold_values_accepts_any():
    case = {**INTERVIEW, "gold": {**INTERVIEW["gold"], "jobStatus": ["screening", "interview"]}}
    assert et.score_case(case, verdict())["job_status"] is True


def test_no_answer_scores_as_wrong_not_as_skipped():
    s = et.score_case(INTERVIEW, None)
    assert s["answered"] is False and s["category"] is False


def test_consistency_compares_repeats():
    a = {"x": verdict(), "y": verdict()}
    b = {"x": verdict(), "y": verdict(category="Personal")}
    scores = [[et.score_case(INTERVIEW, v) for v in vs.values()] for vs in (a, b)]
    assert et.aggregate(scores, [a, b])["consistency"] == 0.5


def test_a_reply_answer_that_changes_between_repeats_is_inconsistent():
    a = {"x": verdict()}
    b = {"x": verdict(replyExpected=False)}
    scores = [[et.score_case(INTERVIEW, v) for v in vs.values()] for vs in (a, b)]
    assert et.aggregate(scores, [a, b])["consistency"] == 0.0
    assert et.aggregate(scores, [a, b])["reply_steady"] == 0.0


# ---------- cuts ----------

def test_cuts_are_numbers_or_full():
    assert et.parse_chars(["600", "1500", "full"]) == [600, 1500, None]
    for bad in ("0", "-5", "600c", "all"):
        with pytest.raises(ValueError):
            et.parse_chars([bad])


def test_the_full_body_is_never_cut():
    body = "x" * 10_000
    assert len(body[:et.body_limit(None)]) == 10_000
    assert int(float(et.body_limit(None))) == et.body_limit(None), "judge.ts reads the cut as a JSON number"
    assert et.variant_name(None) == "full" and et.variant_name(600) == "600"


def test_the_summary_lists_the_cuts_in_plain_words():
    python = et.PythonJudge.through
    s = et.summary_text(50, 5, [600, 1000, 4000, None], python, 600)
    assert ("each classified 5 times at each cut (the first 600, 1,000 and 4,000 characters and the whole body)"
            in s)
    assert s.endswith("Before: the first 600 characters of each body, as the dashboard sends today. "
                      "After: the whole body.")
    assert et.summary_text(50, 8, [600], python, 600).endswith(
        "(the first 600 characters) by Claude Haiku through the dashboard's own classify.llm_verdicts. Before: the "
        "first 600 characters of each body, as the dashboard sends today.")


def test_only_the_cut_the_dashboard_sends_is_called_todays():
    """The dashboard's cut moved from 600 to 1,500, and the TypeScript judge isn't what it runs yet."""
    assert "as the dashboard sends today" not in et.summary_text(50, 5, [600, None], et.PythonJudge.through, 1500)
    s = et.summary_text(50, 5, [1500], et.TypeScriptJudge.through, et.TypeScriptJudge.production)
    assert s.endswith("through the dashboard's judge.ts, the TypeScript port of classify.llm_verdicts. Before: the "
                      "first 1,500 characters of each body.")


def test_chars_sent_is_what_the_cut_lets_through():
    cases = [{"body": "a" * 100}, {"body": "b" * 1000}]
    assert et.chars_sent(cases, 600) == 350.0
    assert et.chars_sent(cases, None) == 550.0


# ---------- reply groups ----------

def tagged(cid, tag, reply):
    return {"id": cid, "tags": [tag], "gold": {**INTERVIEW["gold"], "replyExpected": reply}}


def test_tag_scores_rate_the_reply_on_each_group_and_how_steady_it_is():
    cases = [tagged("a", "confirm-by-reply", True), tagged("b", "confirm-by-reply", True),
             tagged("c", "automated-no-reply", False)]
    runs = [{"a": verdict(replyExpected=True), "b": verdict(replyExpected=False), "c": verdict(replyExpected=False)},
            {"a": verdict(replyExpected=True), "b": verdict(replyExpected=True), "c": verdict(replyExpected=False)}]
    scores = [[et.score_case(c, vs[c["id"]]) for c in cases] for vs in runs]
    got = et.tag_scores(cases, scores, runs)
    assert got["confirm-by-reply"] == {"cases": 2, "reply": 0.75, "reply_steady": 0.5}
    assert got["automated-no-reply"] == {"cases": 1, "reply": 1.0, "reply_steady": 1.0}


# ---------- calibration ----------

def dated(cid, date="2026-10-13", time="11:00"):
    return {"id": cid, "gold": {**INTERVIEW["gold"], "event": {"date": date, "time": time}}}


def entry(certainty, date="2026-10-13", time="11:00"):
    return verdict(event={"date": date, "time": time, "certainty": certainty})


def test_calibration_puts_each_entry_in_its_band_with_how_often_it_was_right():
    cases = [dated("a"), dated("b"), dated("c"), dated("d")]
    runs = [{"a": entry(95), "b": entry(95), "c": entry(70), "d": entry(70, time="12:00")}]
    cal = et.calibration(cases, runs)
    assert cal["entries"] == 4 and cal["cases"] == 4 and cal["unrated"] == 0
    assert cal["bands"] == [{"band": "70-79", "entries": 2, "certainty": 70.0, "right": 0.5},
                            {"band": "95-100", "entries": 2, "certainty": 95.0, "right": 1.0}]
    # Brier: (0.05^2 * 2 + 0.3^2 + 0.7^2) / 4; ECE: half the entries 0.2 off, half 0.05 off
    assert cal["brier"] == round((0.0025 * 2 + 0.09 + 0.49) / 4, 4)
    assert cal["ece"] == round(0.5 * 0.2 + 0.5 * 0.05, 4)


def test_an_entry_where_none_belongs_counts_as_wrong_and_a_missed_date_not_at_all():
    no_event = {"id": "n", "gold": {**INTERVIEW["gold"], "event": None}}
    cases = [no_event, dated("m")]
    cal = et.calibration(cases, [{"n": entry(90), "m": verdict(event=None)}])
    assert cal["entries"] == 1 and cal["right"] == 0.0 and cal["bands"][0]["band"] == "90-94"


def test_an_entry_without_a_certainty_is_counted_apart():
    cal = et.calibration([dated("a")], [{"a": verdict()}])
    assert (cal["entries"], cal["unrated"], cal["brier"]) == (0, 1, None)


def test_per_case_gives_each_case_its_rates_and_mean_certainty():
    cases = [dated("a"), {"id": "n", "gold": {**INTERVIEW["gold"], "event": None, "replyExpected": None}}]
    runs = [{"a": entry(90), "n": verdict(event=None)}, {"a": entry(70, time="12:00"), "n": verdict(event=None)}]
    scores = [[et.score_case(c, vs[c["id"]]) for c in cases] for vs in runs]
    got = et.per_case(cases, scores, runs)
    assert got["a"] == {"event_found": 0.5, "event_right": 0.5, "reply": 1.0, "certainty": 80.0}
    assert "n" not in got, "a case with nothing scored and no entries has no row"


def test_an_unscored_optional_entry_is_left_out():
    case = {"id": "o", "gold": {**INTERVIEW["gold"], "event": None, "event_optional": True}}
    assert et.calibration([case], [{"o": entry(80)}])["entries"] == 0


# ---------- token meter ----------

class FakeSubprocess:
    TimeoutExpired = TimeoutError

    def __init__(self, stdout: str | None):
        self.stdout, self.cmds = stdout, []

    def run(self, cmd, **kwargs):
        import subprocess
        self.cmds.append(cmd)
        if self.stdout is None:
            raise self.TimeoutExpired("no answer in time")
        return subprocess.CompletedProcess(cmd, 0, stdout=self.stdout, stderr="")


READY = '{"ready":true,"version":"19.1.1"}\n'


def gateway(status: int, body: dict) -> str:
    """What `omp auth-gateway stdio` prints for one request."""
    import json
    return READY + json.dumps({"id": 1, "status": status, "body": body}) + "\n"


def test_the_meter_hands_a_call_back_untouched_and_keeps_its_usage():
    said = gateway(200, {"choices": [{"message": {"content": "[]", "reasoning_content": "..."}}],
                         "usage": {"prompt_tokens": 1620, "completion_tokens": 600, "total_tokens": 2220,
                                   "prompt_tokens_details": {"cached_tokens": 1215}}})
    real = FakeSubprocess(said)
    meter = et.Meter(real)
    assert meter.run(["omp", "auth-gateway", "stdio"], input="{}").stdout == said
    assert real.cmds == [["omp", "auth-gateway", "stdio"]]
    assert meter.TimeoutExpired is TimeoutError, "the rest of the module is the real one"
    assert et.token_use(meter.take(), mails=12) == {"calls": 1, "unmetered": 0, "input_per_mail": 135.0,
                                                    "input_per_call": 1620, "cache_read_share": 0.75,
                                                    "output_per_mail": 50.0}
    assert meter.take() == [], "take empties the meter for the next variant"


@pytest.mark.parametrize("stdout", [gateway(529, {"error": {"message": "overloaded"}}), READY, "", "omp: not signed in"],
                         ids=["refused", "no-answer", "nothing-printed", "crashed"])
def test_a_call_haiku_didnt_answer_is_counted_unmetered(stdout):
    meter = et.Meter(FakeSubprocess(stdout))
    assert meter.run(["omp"]).stdout == stdout, "classify still gets it, to say what went wrong"
    assert et.token_use(meter.take(), mails=12) == {"calls": 1, "unmetered": 1, "input_per_mail": None,
                                                    "input_per_call": None, "cache_read_share": None,
                                                    "output_per_mail": None}


def test_a_call_that_times_out_is_counted_unmetered_and_still_raises():
    meter = et.Meter(FakeSubprocess(None))
    with pytest.raises(TimeoutError):
        meter.run(["omp"])
    assert meter.take() == [et.UNMETERED]


def test_an_answer_without_usage_stops_the_eval():
    with pytest.raises(KeyError, match="usage"):
        et.Meter(FakeSubprocess(gateway(200, {"choices": []}))).run(["omp"])


def test_token_use_counts_every_call_in_a_metered_batch():
    batch = {"calls": 2, "metered": True, "input": 21000, "cache_read": 20000, "output": 300}
    assert et.token_use([batch, et.UNMETERED], mails=12) == {
        "calls": 3, "unmetered": 1, "input_per_mail": 1750.0, "input_per_call": 10500,
        "cache_read_share": round(20000 / 21000, 3), "output_per_mail": 25.0}


# ---------- the two judges ----------

def test_the_python_judge_reads_the_dashboards_cut_before_replacing_it(tmp_path, monkeypatch):
    import subprocess
    import sys
    (tmp_path / "classify.py").write_text(
        "import subprocess\nBODY_CHARS = 1500\nINSTRUCTIONS = 'sort these'\n"
        "def llm_verdicts(msgs, model, timeout):\n    return {0: {'cut': BODY_CHARS, 'model': model}}\n",
        encoding="utf-8")
    monkeypatch.delitem(sys.modules, "classify", raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        judge = et.PythonJudge(tmp_path)
        classify = sys.modules["classify"]
        assert judge.verdicts([{}], 600) == {0: {"cut": 600, "model": "haiku"}}
        assert judge.production == 1500 and judge.instructions() == "sort these"
        assert classify.subprocess is judge.meter, "its Haiku calls are counted"
        judge.close()
        assert classify.BODY_CHARS == 1500 and classify.subprocess is subprocess, "the module is left as it was"
    finally:
        sys.modules.pop("classify", None)


class FakeBun:
    """Stands in for subprocess.run under the TypeScript judge."""

    def __init__(self, stdout="{}", code=0, stderr=""):
        self.stdout, self.code, self.stderr, self.asked = stdout, code, stderr, []

    def __call__(self, cmd, **kwargs):
        import subprocess
        self.asked.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, self.code, stdout=self.stdout, stderr=self.stderr)


USAGE = 'USAGE {"calls":1,"input":21000,"output":300,"cacheRead":20000}'


def test_the_typescript_judge_sends_the_batch_on_stdin_and_reads_verdicts_by_place():
    import json
    from pathlib import Path
    bun = FakeBun('{"0": {"category": "Work"}, "2": {"category": "Finance"}}', stderr=USAGE + "\n")
    judge = et.TypeScriptJudge(Path("comms"), "bun", run=bun)
    batch = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    assert judge.verdicts(batch, 1500) == {0: {"category": "Work"}, 2: {"category": "Finance"}}
    cmd, kwargs = bun.asked[0]
    assert cmd == ["bun", "judge.ts", "verdicts"] and kwargs["cwd"] == Path("comms")
    assert json.loads(kwargs["input"]) == {"messages": batch, "model": "haiku", "timeoutSeconds": 180,
                                           "bodyChars": 1500}


def test_the_typescript_judge_meters_its_usage_line_and_passes_on_the_rest(capsys):
    from pathlib import Path
    bun = FakeBun("{}", stderr="mail 2: Haiku timed out\n" + USAGE + "\n")
    judge = et.TypeScriptJudge(Path("comms"), "bun", run=bun)
    judge.verdicts([{"id": "a"}, {"id": "b"}, {"id": "c"}], 1500)
    use = et.token_use(judge.take_calls(), mails=3)
    assert (use["calls"], use["unmetered"], use["input_per_mail"], use["output_per_mail"]) == (1, 0, 7000.0, 100.0)
    assert use["cache_read_share"] == round(20000 / 21000, 3), "input counts the cached tokens too"
    assert capsys.readouterr().err == "judge.ts: mail 2: Haiku timed out\n", "the usage line isn't echoed"


def test_a_judge_ts_without_a_usage_line_stops_the_eval():
    from pathlib import Path
    judge = et.TypeScriptJudge(Path("comms"), "bun", run=FakeBun("{}"))
    with pytest.raises(RuntimeError, match="no USAGE line"):
        judge.verdicts([{"id": "a"}], 600)


def test_a_judge_that_exits_badly_stops_the_eval():
    from pathlib import Path
    judge = et.TypeScriptJudge(Path("comms"), "bun", run=FakeBun("", code=1, stderr="Module not found"))
    with pytest.raises(RuntimeError, match="Module not found"):
        judge.verdicts([{"id": "a"}], 600)


def test_bun_is_found_by_what_ql_bun_names_or_not_at_all(monkeypatch):
    import sys
    monkeypatch.setenv("QL_BUN", sys.executable)
    assert et.find_bun().lower() == sys.executable.lower()
    monkeypatch.setenv("QL_BUN", "no-such-bun-anywhere")
    with pytest.raises(RuntimeError, match="no-such-bun-anywhere"):
        et.find_bun()


def test_an_eval_with_no_omp_to_sort_its_misses_stops_before_it_asks_haiku(monkeypatch):
    from qualitylab import omp
    monkeypatch.delenv("QL_OMP", raising=False)
    monkeypatch.setattr(omp.shutil, "which", lambda name: None)
    monkeypatch.setattr(et, "load_judge", lambda name: pytest.fail("a judge was loaded"))
    with pytest.raises(omp.OmpError, match="QL_OMP"):
        et.main(repeats=1, chars=[600])


def test_mail_goes_in_batches_of_twelve_and_one_left_out_has_no_verdict():
    cases = [{"id": f"c{i}", "from": ["N", "n@example.com"], "subject": "s", "body": "b", "bulk": False}
             for i in range(14)]
    sizes = []

    class Judge:
        def verdicts(self, batch, body_chars):
            sizes.append((len(batch), body_chars))
            return {i: {"for": m["id"]} for i, m in enumerate(batch) if m["id"] != "c13"}

    got = et.classify_all(Judge(), cases, RECEIVED, 600)
    assert sorted(sizes) == [(2, 600), (12, 600)]
    assert got["c0"] == {"for": "c0"} and got["c12"] == {"for": "c12"}, "a verdict's place is its place in its batch"
    assert got["c13"] is None and len(got) == 14


def test_only_the_production_judges_own_run_is_the_pages():
    assert et.record_path("S", "python", "") == et.EVALS / "S-email.json"
    assert et.record_path("S", "typescript", "") == et.EXPERIMENTS / "S-email-typescript.json"
    assert et.record_path("S", "python", "judges") == et.EXPERIMENTS / "S-email-judges.json"
    assert et.record_path("S", "typescript", "judges") == et.EXPERIMENTS / "S-email-typescript-judges.json"


# ---------- two records side by side ----------

def test_a_repeat_with_no_answer_is_a_different_answer():
    a, b = {"x": verdict()}, {"x": None}
    scores = [[et.score_case(INTERVIEW, vs["x"])] for vs in (a, b)]
    assert et.aggregate(scores, [a, b])["consistency"] == 0.0
    assert et.answers([INTERVIEW], [a, b])["x"] == [["Work", "interview", ["SUPER IMPORTANT"], True,
                                                     ["2026-10-13", "11:00"]], None]


def record(judge, runs, cut="1500"):
    """A record as main() writes it, as far as agreement() reads it: cases a and b, one verdict set per repeat."""
    cases = [dated("a"), dated("b")]
    scores = [[et.score_case(c, vs[c["id"]]) for c in cases] for vs in runs]
    return {"judge": judge, "classifier": {"commit": "abc1234"}, "repeats": len(runs),
            "variants": [{"name": cut, "scores": et.aggregate(scores, runs, cases),
                          "by_repeat": et.by_repeat(scores), "answers": et.answers(cases, runs)}]}


BOTH_RIGHT = {"a": verdict(), "b": verdict()}


def test_chance_is_the_share_of_dealings_at_least_as_far_apart():
    assert et.chance([1.0] * 4, [0.5] * 4) == round(2 / 70, 4), "only the deal itself and its mirror, of 70"
    assert et.chance([1.0] * 5, [1.0, 1.0, 1.0, 1.0, 0.98]) == 1.0, "one flicker: wherever it's dealt, the same gap"
    assert et.chance([0.9, 0.8, 1.0, 0.9], [0.9, 1.0, 0.8, 0.9]) == 1.0, "no gap at all"


def test_a_judge_that_swings_where_the_other_holds_is_apart():
    """The two judges' first run, dates caught per repeat. The swinging judge's own spread is wider than the
    gap, which a rule that measured noise by spread called agreement. Only 12 of the 252 dealings are this far
    apart: all four low repeats in one hand with any one of the six high ones, and those hands' mirrors."""
    odds = et.chance([0.6842, 0.6842, 0.6842, 0.7895, 0.5789], [0.7895] * 5)
    assert odds == round(12 / 252, 4) and odds < et.RARE


def test_a_single_flicker_is_within_the_noise():
    python = record("python", [BOTH_RIGHT] * 3 + [{"a": verdict(), "b": verdict(category="Personal")}])
    typescript = record("typescript", [BOTH_RIGHT] * 4)
    got = et.agreement(typescript, python)
    row = next(r for r in got["cuts"][0]["scores"] if r["key"] == "category")
    assert row == {"key": "category", "this": {"score": 1.0, "low": 1.0, "high": 1.0},
                   "that": {"score": 0.875, "low": 0.5, "high": 1.0}, "gap": 0.125, "chance": 1.0, "within": True}
    assert got["within_noise"] is True
    assert got["that"] == {"judge": "python", "classifier": "abc1234", "repeats": 4}
    assert got["cuts"][0]["differing"] == [
        {"id": "b", "field": "category", "apart": 0.25, "this": [{"said": "Work", "repeats": 4}],
         "that": [{"said": "Personal", "repeats": 1}, {"said": "Work", "repeats": 3}]}]


def test_a_steady_difference_is_outside_the_noise_and_names_its_case():
    python = record("python", [BOTH_RIGHT] * 4)
    typescript = record("typescript", [{"a": verdict(), "b": verdict(category="Personal")}] * 4)
    got = et.agreement(typescript, python)
    row = next(r for r in got["cuts"][0]["scores"] if r["key"] == "category")
    assert (row["gap"], row["chance"], row["within"]) == (0.5, round(2 / 70, 4), False)
    assert got["within_noise"] is False
    assert got["cuts"][0]["differing"] == [
        {"id": "b", "field": "category", "apart": 1.0, "this": [{"said": "Personal", "repeats": 4}],
         "that": [{"said": "Work", "repeats": 4}]}]
    told = et.describe_agreement(got)
    assert "APART" in told and 'b category, 1.0 apart: "Personal" x4 beside "Work" x4' in told


def test_answers_that_never_meet_show_even_when_the_scores_match():
    """Both judges get b's time wrong, each its own way: the same rates, and never one answer in common."""
    python = record("python", [{"a": verdict(), "b": entry(90, time="10:00")}] * 4)
    typescript = record("typescript", [{"a": verdict(), "b": entry(90, time="12:00")}] * 4)
    got = et.agreement(typescript, python)
    assert got["within_noise"] is True
    assert got["cuts"][0]["differing"] == [
        {"id": "b", "field": "event", "apart": 1.0, "this": [{"said": ["2026-10-13", "12:00"], "repeats": 4}],
         "that": [{"said": ["2026-10-13", "10:00"], "repeats": 4}]}]


def test_records_that_cant_be_compared_are_refused():
    runs = [BOTH_RIGHT] * 4
    old = record("python", runs)
    del old["variants"][0]["by_repeat"]
    with pytest.raises(ValueError, match="kept one by one"):
        et.agreement(record("typescript", runs), old)
    with pytest.raises(ValueError, match="needs 4 or more"):
        et.agreement(record("typescript", runs[:3]), record("python", runs)), "three a side can't show a difference"
    with pytest.raises(ValueError, match="share no cut"):
        et.agreement(record("typescript", runs, cut="600"), record("python", runs))
    with pytest.raises(ValueError, match="11 a side"):
        et.chance([1.0] * 12, [1.0] * 12)
