"""The headless model call (qualitylab/omp.py): what it asks omp for and what it makes of omp's answer, with no model."""
import json
import subprocess

import pytest

from qualitylab import omp

pytestmark = [pytest.mark.unit, pytest.mark.area("report")]

SCHEMA = {"type": "object", "required": ["verdicts"], "properties": {"verdicts": {"type": "array", "maxItems": 2, "items": {
    "type": "object", "required": ["id", "kind"],
    "properties": {"id": {"type": "string"}, "kind": {"enum": ["prompt gap", "rubric gap"]}}}}}}


def event(role: str, text: str, *, model: str = "claude-sonnet-4-5", cost: float = 0.0, stop: str = "stop", **more) -> str:
    """One --mode json line, shaped as omp 18 writes a message_end."""
    message = {"role": role, "content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": text}],
               "model": model, "stopReason": stop, "usage": {"cost": {"total": cost}}, **more}
    return json.dumps({"type": "message_end", "message": message})


def lines(*events: str) -> str:
    return "\n".join([json.dumps({"type": "agent_start"}), *events, json.dumps({"type": "agent_end"})]) + "\n"


GOOD = json.dumps({"verdicts": [{"id": "c1", "kind": "rubric gap"}]})


class Run:
    def __init__(self, stdout: str = "", code: int = 0, stderr: str = "", raises=None) -> None:
        self.stdout, self.code, self.stderr, self.raises, self.asked = stdout, code, stderr, raises, []

    def __call__(self, cmd, **kwargs):
        self.asked.append((cmd, kwargs))
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(cmd, self.code, self.stdout, self.stderr)


@pytest.fixture(autouse=True)
def on_path(monkeypatch):
    monkeypatch.delenv("QL_OMP", raising=False)
    monkeypatch.setattr(omp.shutil, "which", lambda name: "/bin/omp" if name == "omp" else None)


def test_the_context_goes_on_stdin_and_the_model_gets_nothing_else():
    run = Run(lines(event("user", "x"), event("assistant", GOOD)))
    omp.ask("Sort these misses.", "CONTEXT", SCHEMA, model="haiku", run=run)
    cmd, kwargs = run.asked[0]
    assert cmd[:3] == ["/bin/omp", "-p", "Sort these misses."]
    assert kwargs["input"] == "CONTEXT"
    assert cmd[cmd.index("--model") + 1] == "haiku" and cmd[cmd.index("--mode") + 1] == "json"
    for flag in ("--no-tools", "--no-context-files", "--no-skills", "--no-rules", "--no-extensions", "--no-session"):
        assert flag in cmd
    assert json.dumps(SCHEMA) in cmd[cmd.index("--system-prompt") + 1]


def test_ql_omp_names_the_program_and_its_arguments(monkeypatch):
    monkeypatch.setenv("QL_OMP", json.dumps(["bun.exe", "launch/omp.ts"]))
    run = Run(lines(event("assistant", GOOD)))
    omp.ask("i", "c", SCHEMA, run=run)
    assert run.asked[0][0][:3] == ["bun.exe", "launch/omp.ts", "-p"]


@pytest.mark.parametrize("value", ["bun.exe launch/omp.ts", "[]", '["bun.exe", 3]'])
def test_a_ql_omp_that_isnt_a_list_of_words_is_refused(monkeypatch, value):
    monkeypatch.setenv("QL_OMP", value)
    with pytest.raises(omp.OmpError, match="QL_OMP"):
        omp.ask("i", "c", SCHEMA, run=Run())


def test_the_reply_is_the_last_answer_with_every_answers_cost():
    run = Run(lines(event("assistant", "thinking it over", cost=0.01),
                    event("assistant", "```json\n" + GOOD + "\n```", cost=0.02, model="claude-haiku-4-5")))
    reply = omp.ask("i", "c", SCHEMA, run=run)
    assert reply.data == json.loads(GOOD)
    assert reply.model == "claude-haiku-4-5"
    assert reply.cost_usd == pytest.approx(0.03)


@pytest.mark.parametrize("answer, why", [
    ('{"verdicts": [{"id": "c1"}]}', r"verdicts\[0\] is missing \['kind'\]"),
    ('{"verdicts": [{"id": "c1", "kind": "product gap"}]}', "not one of"),
    ('{"verdicts": [{"id": 1, "kind": "rubric gap"}]}', "should be a string"),
    ('{"verdicts": [' + ",".join(['{"id": "c", "kind": "rubric gap"}'] * 3) + "]}", "more than 2"),
    ("Here are the verdicts.", "isn't JSON"),
    ("[1, 2]", "not an object"),
])
def test_an_answer_off_the_schema_fails_the_call(answer, why):
    with pytest.raises(omp.OmpError, match=why):
        omp.ask("i", "c", SCHEMA, run=Run(lines(event("assistant", answer))))


@pytest.mark.parametrize("run, why", [
    (Run(lines(event("user", "x"))), "no answer"),
    (Run(lines(event("assistant", "", stop="error", errorMessage="overloaded"))), "overloaded"),
    (Run("", code=1, stderr="starting\nomp: not signed in\n"), "exited 1: omp: not signed in"),
    (Run(raises=subprocess.TimeoutExpired("omp", 5)), "within 5s"),
])
def test_omp_failing_says_how(run, why):
    with pytest.raises(omp.OmpError, match=why):
        omp.ask("i", "c", SCHEMA, timeout=5, run=run)


def test_a_schema_keyword_check_doesnt_hold_is_refused_rather_than_skipped():
    with pytest.raises(ValueError, match="minLength"):
        omp.check("x", {"type": "string", "minLength": 3})


def test_the_suites_own_schemas_are_all_checkable():
    from qualitylab import analyst
    from qualitylab.evals import email_triage
    omp.check({"overview": {"headline": "h", "paragraphs": ["p"], "points": [{"kind": "good", "text": "t", "tests": ["a"]}]},
               "suggestions": [{"title": "t", "why": "w", "kind": "speed", "effort": "small", "evidence": ["e"]}]},
              analyst.SCHEMA)
    omp.check({"verdicts": [{"id": "c", "kind": "prompt gap", "reason": "r"}]}, email_triage.JUDGE_SCHEMA)
