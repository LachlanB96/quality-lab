"""One headless model call through Oh My Pi (`omp -p`), with an answer held to a JSON Schema.

The long context goes in on stdin (no command-line length limit), the instruction is the prompt, and
the system prompt is only the schema the answer has to match. No tools, no context files, skills or
rules, no saved session: the model only sees what it's given here. omp has no schema flag, so the
answer is checked against the schema here, and one that doesn't match fails the call.

`omp --mode json` prints its events as lines; each answer the model gives is an assistant's
`message_end`, carrying the model that gave it and what it cost.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass


class OmpError(RuntimeError):
    pass


@dataclass
class Reply:
    data: dict
    model: str        # the model id that answered, e.g. "claude-sonnet-4-5"
    cost_usd: float
    seconds: float


def find_omp() -> list[str]:
    """omp's program and arguments: what QL_OMP names, as a JSON list (where the omp on PATH is a shell script a
    process can't start), or `omp` on PATH."""
    named = os.environ.get("QL_OMP")
    if named:
        try:
            line = json.loads(named)
        except json.JSONDecodeError as e:
            raise OmpError(f"QL_OMP isn't JSON: {named[:200]}") from e
        if not (isinstance(line, list) and line and all(isinstance(s, str) and s for s in line)):
            raise OmpError(f"QL_OMP should be a JSON list of omp's program and its arguments: {named[:200]}")
        return line
    found = shutil.which("omp")
    if found:
        return [found]
    raise OmpError("can't find omp: put it on PATH or set QL_OMP to its program and arguments, as a JSON list")


def system_prompt(schema: dict) -> str:
    return ("Answer with one JSON object and nothing else: no prose, no code fence. "
            "It must match this JSON Schema:\n" + json.dumps(schema))


def command(omp: list[str], instruction: str, schema: dict, model: str) -> list[str]:
    return [*omp, "-p", instruction, "--mode", "json", "--model", model, "--system-prompt", system_prompt(schema),
            "--no-tools", "--no-context-files", "--no-skills", "--no-rules", "--no-extensions", "--no-lsp",
            "--no-session", "--no-title"]


def answers(stdout: str) -> list[dict]:
    """Every assistant's message_end in omp's --mode json lines, in order."""
    said = []
    for line in stdout.splitlines():
        if '"message_end"' not in line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = event.get("message") or {}
        if event.get("type") == "message_end" and msg.get("role") == "assistant":
            said.append(msg)
    return said


def text_of(msg: dict) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    return "\n".join(b.get("text", "") for b in content or [] if b.get("type") == "text").strip()


def parse_json(text: str) -> dict:
    """The answer's JSON object, inside a code fence or not."""
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
        body = body.rsplit("```", 1)[0]
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        raise OmpError(f"the answer isn't JSON: {text[:300]}") from e
    if not isinstance(data, dict):
        raise OmpError(f"the answer is JSON but not an object: {text[:300]}")
    return data


_TYPES = {"object": dict, "array": list, "string": str}
_KEYWORDS = {"type", "required", "properties", "items", "enum", "maxItems"}


def check(value, schema: dict, where: str = "answer") -> None:
    """Holds value to the part of JSON Schema these schemas use; a keyword outside it is refused, never skipped."""
    unknown = set(schema) - _KEYWORDS
    if unknown:
        raise ValueError(f"the schema at {where} uses {sorted(unknown)}, which check() doesn't hold answers to")
    kind = schema.get("type")
    if kind is not None and not isinstance(value, _TYPES[kind]):
        raise OmpError(f"{where} should be a {kind}, got {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise OmpError(f"{where} is {value!r}, not one of {schema['enum']}")
    if isinstance(value, dict):
        missing = [k for k in schema.get("required", []) if k not in value]
        if missing:
            raise OmpError(f"{where} is missing {missing}")
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                check(value[k], sub, f"{where}.{k}")
    if isinstance(value, list):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise OmpError(f"{where} has {len(value)} items, more than {schema['maxItems']}")
        for i, item in enumerate(value):
            check(item, schema.get("items", {}), f"{where}[{i}]")


def read_reply(stdout: str, schema: dict, seconds: float) -> Reply:
    said = answers(stdout)
    if not said:
        raise OmpError("omp gave no answer")
    last = said[-1]
    if last.get("stopReason") in ("error", "aborted"):
        raise OmpError(f"omp reported an error: {last.get('errorMessage') or last.get('stopReason')}")
    data = parse_json(text_of(last))
    check(data, schema)
    cost = sum(((m.get("usage") or {}).get("cost") or {}).get("total") or 0 for m in said)
    return Reply(data=data, model=last.get("model") or "", cost_usd=round(float(cost), 6), seconds=round(seconds, 1))


def ask(instruction: str, context: str, schema: dict, *, model: str = "sonnet", timeout: int = 900, run=subprocess.run) -> Reply:
    started = time.monotonic()
    try:
        proc = run(command(find_omp(), instruction, schema, model), input=context, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise OmpError(f"no answer within {timeout}s") from e
    if proc.returncode != 0:
        last = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        raise OmpError(f"omp exited {proc.returncode}: {last[0][:300]}")
    return read_reply(proc.stdout, schema, time.monotonic() - started)
