from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path

NONEMPTY_SEARCH_RE = re.compile(
    r"^\d+ states generated, [1-9]\d* distinct states found, 0 states left on queue\.$",
    re.MULTILINE,
)
ACTION_COVERAGE_RE = re.compile(
    r"^<([A-Za-z][A-Za-z0-9_]*)\s+line\s+\d+,\s+col\s+\d+\s+to\s+line\s+\d+,\s+col\s+\d+\s+of\s+module\s+([A-Za-z][A-Za-z0-9_]*)>:\s+(\d+):(\d+)"
)
TLA_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TLA_KEYWORDS = frozenset({
    "ACTION", "ASSUME", "ASSUMPTION", "AXIOM", "BY", "CASE", "CHOOSE", "CONSTANT", "CONSTANTS",
    "COROLLARY", "DEF", "DEFINE", "DEFS", "DOMAIN", "ELSE", "ENABLED", "EXCEPT", "EXTENDS",
    "HAVE", "HIDE", "IF", "IN", "INSTANCE", "LAMBDA", "LEMMA", "LET", "LOCAL", "MODULE",
    "NEW", "OBVIOUS", "OMITTED", "ONLY", "OTHER", "PICK", "PROOF", "PROPOSITION", "PROVE",
    "QED", "RECURSIVE", "SF_", "STATE", "SUBSET", "SUFFICES", "TAKE", "TEMPORAL", "THEN",
    "THEOREM", "UNCHANGED", "UNION", "USE", "VARIABLE", "VARIABLES", "WF_", "WITH", "WITNESS",
})
CFG_KEYWORDS = frozenset({
    "SPECIFICATION", "INIT", "NEXT", "CONSTANT", "CONSTANTS", "INVARIANT", "INVARIANTS",
    "PROPERTY", "PROPERTIES", "CONSTRAINT", "CONSTRAINTS", "ACTION_CONSTRAINT", "ACTION_CONSTRAINTS",
    "SYMMETRY", "VIEW", "CHECK_DEADLOCK", "ALIAS", "POSTCONDITION",
})


class TraceValidationError(RuntimeError):
    pass


def _tla_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _validate_tla_field(key: object) -> str:
    if not isinstance(key, str) or not TLA_IDENT_RE.fullmatch(key) or key in TLA_KEYWORDS:
        raise ValueError(f"Invalid TLA+ record field name: {key!r}")
    return key


def to_tla_value(value: object) -> str:
    if value is None:
        return '"NONE"'
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _tla_string(value)
    if isinstance(value, list):
        return "<<" + ", ".join(to_tla_value(item) for item in value) + ">>"
    if isinstance(value, Mapping):
        if not value:
            return "[x \\in {} |-> x]"
        entries = ", ".join(f"{_validate_tla_field(key)} |-> {to_tla_value(val)}" for key, val in value.items())
        return f"[{entries}]"
    raise TypeError(f"Unsupported trace value type: {type(value).__name__}")


def render_trace_data_module(events: Sequence[Mapping[str, object]]) -> str:
    entries = ",\n".join(f"  {to_tla_value(event)}" for event in events)
    return f"---- MODULE TraceData ----\nEXTENDS Integers, Sequences\n\nTraceLog == <<\n{entries}\n>>\n====\n"


def _parse_ndjson(text: str, source: str) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for line_no, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise TraceValidationError(f"{source}:{line_no}: invalid JSON: {exc.msg}") from exc
        if not isinstance(item, dict):
            raise TraceValidationError(f"{source}:{line_no}: expected JSON object, got {type(item).__name__}")
        events.append(item)
    if not events:
        raise TraceValidationError(f"{source}: trace contains no events")
    return events


def load_ndjson(path: Path) -> list[dict[str, object]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TraceValidationError(f"{path}: {exc}") from exc
    return _parse_ndjson(text, str(path))


def parse_action_coverage(output: str) -> dict[str, int]:
    hits: Counter[str] = Counter()
    for line in output.splitlines():
        match = ACTION_COVERAGE_RE.match(line.strip())
        if match:
            hits[match.group(1)] += max(int(match.group(3)), int(match.group(4)))
    return dict(hits)


def _checks_trace_accepted(cfg_text: str) -> bool:
    section = None
    for line in cfg_text.splitlines():
        for token in line.split("\\*", 1)[0].split():
            if token in CFG_KEYWORDS:
                section = token
            elif token == "TraceAccepted" and section in {"PROPERTY", "PROPERTIES"}:
                return True
    return False


def _load_trace_spec(spec: Path) -> Path:
    if spec.is_file():
        trace_tla = spec
    elif spec.is_dir():
        candidates = sorted(spec.glob("*Trace.tla"))
        if len(candidates) != 1:
            raise TraceValidationError(f"Expected exactly one *Trace.tla in {spec}, found {candidates}")
        trace_tla = candidates[0]
    else:
        raise TraceValidationError(f"Unknown TLA+ spec path: {spec}")
    trace_cfg = trace_tla.with_suffix(".cfg")
    try:
        cfg_text = trace_cfg.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise TraceValidationError(f"Missing trace config: {trace_cfg}") from exc
    except OSError as exc:
        raise TraceValidationError(f"{trace_cfg}: {exc}") from exc
    if not _checks_trace_accepted(cfg_text):
        raise TraceValidationError(f"{trace_cfg}: trace config must check PROPERTY TraceAccepted")
    return trace_tla


def _configured_checker(
    checker_cmd: str | Sequence[str] | None, env_checker_cmd: str | None
) -> str | Sequence[str] | None:
    template = env_checker_cmd if checker_cmd is None else checker_cmd
    if template is None or (isinstance(template, str) and not template.strip()):
        return None
    return template


def _tlx_template(tlx: str) -> list[str]:
    return [
        tlx.replace("{", "{{").replace("}", "}}"), "check", "{spec}", "-tlc", "-config", "{cfg}",
        "-workers", "1", "-coverage", "1", "-metadir", "{metadir}",
    ]


def build_checker_cmd(template: str | Sequence[str], *, spec: str, cfg: str, metadir: str) -> list[str]:
    try:
        tokens = shlex.split(template) if isinstance(template, str) else list(template)
        if not tokens:
            raise TraceValidationError("Checker command is empty")
        return [token.format(spec=spec, cfg=cfg, metadir=metadir) for token in tokens]
    except (KeyError, IndexError, ValueError) as exc:
        raise TraceValidationError(f"Invalid checker command template {template!r}: {exc}") from exc


def _analyze_run(name: str, event_count: int, returncode: int, stdout: str, stderr: str) -> dict[str, int]:
    combined = stdout + ("\n" + stderr if stderr else "")
    if returncode != 0 or "Model checking completed. No error has been found." not in stdout:
        if returncode == 13 and "Error: Temporal property " in combined:
            combined = "Temporal properties were violated.\n" + combined
        raise TraceValidationError(f"TLA+ trace validation failed for {name} ({event_count} events):\n{combined}")
    if not NONEMPTY_SEARCH_RE.search(stdout):
        raise TraceValidationError(f"{name}: no reachable trace states in the completed search\n{combined}")
    return parse_action_coverage(stdout)


def _missing_actions(hits: Mapping[str, int], require_actions: Sequence[str]) -> list[str]:
    return [action for action in require_actions if hits.get(action, 0) == 0]


def _resolve_checker(checker_cmd: str | Sequence[str] | None) -> str | Sequence[str]:
    template = _configured_checker(checker_cmd, os.environ.get("TLA_CHECKER_CMD"))
    if template is not None:
        return template
    from tla_trace.tlx import ensure_tlx

    try:
        return _tlx_template(str(ensure_tlx()))
    except FileNotFoundError as exc:
        raise TraceValidationError(f"Checker executable not found: {exc}") from exc


def _run_checker(
    trace_tla: Path, module: str, template: str | Sequence[str], name: str
) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix=f"tla-trace-{name}-") as tmp:
        work_dir = Path(tmp)
        for src in trace_tla.parent.iterdir():
            if src.suffix in {".tla", ".cfg"}:
                shutil.copy2(src, work_dir / src.name)
        (work_dir / "TraceData.tla").write_text(module, encoding="utf-8")
        cmd = build_checker_cmd(
            template, spec=trace_tla.name, cfg=trace_tla.with_suffix(".cfg").name, metadir=str(work_dir / "meta")
        )
        try:
            return subprocess.run(cmd, cwd=work_dir, capture_output=True, text=True, check=False)
        except FileNotFoundError as exc:
            raise TraceValidationError(f"Checker executable not found: {exc}") from exc


def validate_traces(
    spec: Path,
    traces: Sequence[Sequence[Mapping[str, object]]],
    *,
    require_actions: Sequence[str] = (),
    checker_cmd: str | Sequence[str] | None = None,
    label: str | None = None,
) -> dict[str, int]:
    name = label or spec.name
    if not traces:
        raise TraceValidationError(f"{name}: no traces supplied")
    if not all(traces):
        raise TraceValidationError(f"{name}: trace contains no events")
    modules = [render_trace_data_module(events) for events in traces]
    trace_tla = _load_trace_spec(spec)
    template = _resolve_checker(checker_cmd)
    hits: Counter[str] = Counter()
    for events, module in zip(traces, modules):
        proc = _run_checker(trace_tla, module, template, name)
        hits.update(_analyze_run(name, len(events), proc.returncode, proc.stdout, proc.stderr))
    missing = _missing_actions(hits, require_actions)
    if missing:
        raise TraceValidationError(
            f"TLA+ trace coverage missing required actions for {name}: {missing} (observed: {sorted(hits)})"
        )
    return dict(hits)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tla-trace",
        description="Validate NDJSON execution traces against a TLA+ specification.",
    )
    parser.add_argument("spec", type=Path, help="Spec directory containing *Trace.tla, or path to a *Trace.tla file")
    parser.add_argument("traces", nargs="+", type=Path, help="NDJSON trace file(s) to validate")
    parser.add_argument(
        "--require-actions",
        default="",
        help="Comma-separated TLA+ action names that must be exercised across the traces",
    )
    parser.add_argument(
        "--checker-cmd",
        default=None,
        help="Checker command template with {spec}, {cfg}, and {metadir} placeholders (overrides TLA_CHECKER_CMD)",
    )
    args = parser.parse_args(argv)
    try:
        required = [item.strip() for item in args.require_actions.split(",") if item.strip()]
        traces = [load_ndjson(path) for path in args.traces]
        validate_traces(args.spec, traces, require_actions=required, checker_cmd=args.checker_cmd)
    except (TraceValidationError, TypeError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
