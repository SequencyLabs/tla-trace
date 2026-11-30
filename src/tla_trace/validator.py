"""Validate NDJSON execution traces against a TLA+ specification."""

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
    lines = [
        "---- MODULE TraceData ----",
        "EXTENDS Integers, Sequences",
        "",
        "TraceLog == <<",
    ]
    for idx, event in enumerate(events):
        suffix = "," if idx + 1 < len(events) else ""
        lines.append(f"  {to_tla_value(event)}{suffix}")
    lines.extend([">>", "====", ""])
    return "\n".join(lines)


def load_ndjson(path: Path) -> list[dict[str, object]]:
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TraceValidationError(f"{path}: {exc}") from exc
    events: list[dict[str, object]] = []
    for line_no, raw in enumerate(content.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise TraceValidationError(f"{path}:{line_no}: invalid JSON: {exc.msg}") from exc
        if not isinstance(item, dict):
            raise TraceValidationError(f"{path}:{line_no}: expected JSON object, got {type(item).__name__}")
        events.append(item)
    if not events:
        raise TraceValidationError(f"{path}: trace contains no events")
    return events


def parse_action_coverage(output: str) -> dict[str, int]:
    hits: dict[str, int] = {}
    for line in output.splitlines():
        match = ACTION_COVERAGE_RE.match(line.strip())
        if match:
            action = match.group(1)
            distinct_states = int(match.group(3))
            total_states = int(match.group(4))
            hits[action] = hits.get(action, 0) + max(distinct_states, total_states)
    return hits


def _has_trace_accepted_property(cfg_text: str) -> bool:
    in_properties = False
    for raw_line in cfg_text.splitlines():
        line = raw_line.split("\\*", 1)[0].strip()
        if not line:
            continue
        tokens = line.split()
        if tokens[0] in CFG_KEYWORDS:
            in_properties = tokens[0] in {"PROPERTY", "PROPERTIES"}
            if in_properties and "TraceAccepted" in tokens[1:]:
                return True
        elif in_properties and "TraceAccepted" in tokens:
            return True
    return False


def _require_trace_accepted(trace_cfg: Path) -> None:
    try:
        cfg_text = trace_cfg.read_text(encoding="utf-8")
    except OSError as exc:
        raise TraceValidationError(f"{trace_cfg}: {exc}") from exc
    if not _has_trace_accepted_property(cfg_text):
        raise TraceValidationError(f"{trace_cfg}: trace config must check PROPERTY TraceAccepted")


def find_trace_spec(spec: Path) -> tuple[Path, Path, Path]:
    if spec.is_file():
        spec_dir = spec.parent
        trace_tla = spec
    elif spec.is_dir():
        trace_tlas = sorted(spec.glob("*Trace.tla"))
        if len(trace_tlas) != 1:
            raise TraceValidationError(f"Expected exactly one *Trace.tla in {spec}, found {trace_tlas}")
        spec_dir = spec
        trace_tla = trace_tlas[0]
    else:
        raise TraceValidationError(f"Unknown TLA+ spec path: {spec}")
    trace_cfg = trace_tla.with_suffix(".cfg")
    if not trace_cfg.is_file():
        raise TraceValidationError(f"Missing trace config: {trace_cfg}")
    return spec_dir, trace_tla, trace_cfg


def build_checker_cmd(
    checker_cmd: str | Sequence[str] | None,
    *,
    spec: str,
    cfg: str,
    metadir: Path,
) -> list[str]:
    raw: str | Sequence[str] | None = checker_cmd if checker_cmd is not None else os.environ.get("TLA_CHECKER_CMD")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        from tla_trace.tlx import ensure_tlx

        return [
            str(ensure_tlx()), "check", spec, "-tlc", "-config", cfg,
            "-workers", "1", "-coverage", "1", "-metadir", str(metadir),
        ]
    values = {"spec": spec, "cfg": cfg, "metadir": str(metadir)}
    try:
        tokens = shlex.split(raw) if isinstance(raw, str) else list(raw)
        if not tokens:
            raise TraceValidationError("Checker command is empty")
        return [token.format(**values) for token in tokens]
    except (KeyError, ValueError) as exc:
        raise TraceValidationError(f"Invalid checker command template {raw!r}: {exc}") from exc


def validate_trace_events(
    spec: Path,
    events: Sequence[Mapping[str, object]],
    *,
    trace_tla: Path | None = None,
    trace_cfg: Path | None = None,
    checker_cmd: str | Sequence[str] | None = None,
    label: str | None = None,
) -> dict[str, int]:
    name = label or spec.name
    if not events:
        raise TraceValidationError(f"{name}: trace contains no events")
    if trace_tla is None or trace_cfg is None:
        spec_dir, found_tla, found_cfg = find_trace_spec(spec)
        trace_tla = trace_tla or found_tla
        trace_cfg = trace_cfg or found_cfg
    else:
        spec_dir = spec.parent if spec.is_file() else spec
    _require_trace_accepted(trace_cfg)
    with tempfile.TemporaryDirectory(prefix=f"tla-trace-{name}-") as tmp:
        work_dir = Path(tmp)
        for src in spec_dir.iterdir():
            if src.suffix in {".tla", ".cfg"}:
                shutil.copy2(src, work_dir / src.name)
        for extra in (trace_tla, trace_cfg):
            if extra.parent.resolve() != spec_dir.resolve():
                shutil.copy2(extra, work_dir / extra.name)
        (work_dir / "TraceData.tla").write_text(render_trace_data_module(events), encoding="utf-8")
        try:
            cmd = build_checker_cmd(checker_cmd, spec=trace_tla.name, cfg=trace_cfg.name, metadir=work_dir / "meta")
            proc = subprocess.run(cmd, cwd=work_dir, capture_output=True, text=True, check=False)
        except FileNotFoundError as exc:
            raise TraceValidationError(f"Checker executable not found: {exc}") from exc
        combined = proc.stdout + ("\n" + proc.stderr if proc.stderr else "")
        if proc.returncode != 0 or "Model checking completed. No error has been found." not in proc.stdout:
            if proc.returncode == 13 and "Error: Temporal property " in combined:
                combined = "Temporal properties were violated.\n" + combined
            raise TraceValidationError(
                f"TLA+ trace validation failed for {name} ({len(events)} events):\n{combined}"
            )
        if not NONEMPTY_SEARCH_RE.search(proc.stdout):
            raise TraceValidationError(f"{name}: no reachable trace states in the completed search\n{combined}")
        return parse_action_coverage(proc.stdout)


def validate_traces(
    spec: Path,
    traces: Sequence[Sequence[Mapping[str, object]]],
    *,
    trace_tla: Path | None = None,
    trace_cfg: Path | None = None,
    require_actions: Sequence[str] | None = None,
    checker_cmd: str | Sequence[str] | None = None,
    label: str | None = None,
) -> dict[str, int]:
    name = label or spec.name
    if not traces:
        raise TraceValidationError(f"{name}: no traces supplied")
    total_hits: dict[str, int] = {}
    for events in traces:
        hits = validate_trace_events(
            spec,
            events,
            trace_tla=trace_tla,
            trace_cfg=trace_cfg,
            checker_cmd=checker_cmd,
            label=name,
        )
        for action, count in hits.items():
            total_hits[action] = total_hits.get(action, 0) + count
    if require_actions:
        missing = [action for action in require_actions if total_hits.get(action, 0) == 0]
        if missing:
            raise TraceValidationError(
                f"TLA+ trace coverage missing required actions for {name}: {missing} (observed: {sorted(total_hits)})"
            )
    return total_hits


def validate_trace_files(
    spec: Path,
    trace_paths: Sequence[Path],
    *,
    trace_tla: Path | None = None,
    trace_cfg: Path | None = None,
    require_actions: Sequence[str] | None = None,
    checker_cmd: str | Sequence[str] | None = None,
    label: str | None = None,
) -> dict[str, int]:
    return validate_traces(
        spec,
        [load_ndjson(path) for path in trace_paths],
        trace_tla=trace_tla,
        trace_cfg=trace_cfg,
        require_actions=require_actions,
        checker_cmd=checker_cmd,
        label=label,
    )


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
        validate_trace_files(args.spec, args.traces, require_actions=required or None, checker_cmd=args.checker_cmd)
    except (TraceValidationError, TypeError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
