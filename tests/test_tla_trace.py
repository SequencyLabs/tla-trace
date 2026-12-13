from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import pytest
from tla_trace import (
    TraceValidationError,
    build_checker_cmd,
    load_ndjson,
    main,
    parse_action_coverage,
    render_trace_data_module,
    to_tla_value,
    validate_traces,
)
from tla_trace.validator import (
    _analyze_run,
    _checks_trace_accepted,
    _configured_checker,
    _missing_actions,
    _parse_ndjson,
    _tlx_template,
)

SMOKE_SPEC = """---- MODULE Counter ----
EXTENDS Naturals
VARIABLE x
Init == x = 0
Inc == x' = x + 1
Reset == x > 0 /\\ x' = 0
Next == Inc \\/ Reset
====
"""

SMOKE_TRACE_SPEC = """---- MODULE CounterTrace ----
EXTENDS Counter, Sequences, TraceData
VARIABLE l
traceVars == <<x, l>>
TraceInit == Init /\\ l = 1
PastInitial == l > 1
StepInc ==
  /\\ l <= Len(TraceLog)
  /\\ TraceLog[l].event = "Inc"
  /\\ Inc
  /\\ x' = TraceLog[l].x
  /\\ l' = l + 1
StepReset ==
  /\\ l <= Len(TraceLog)
  /\\ TraceLog[l].event = "Reset"
  /\\ Reset
  /\\ x' = TraceLog[l].x
  /\\ l' = l + 1
TraceDone == l = Len(TraceLog) + 1 /\\ UNCHANGED traceVars
TraceNext == StepInc \\/ StepReset \\/ TraceDone
TraceSpec == TraceInit /\\ [][TraceNext]_traceVars /\\ WF_traceVars(TraceNext)
TraceAccepted == <>(l = Len(TraceLog) + 1)
====
"""

SMOKE_TRACE_CFG = """SPECIFICATION TraceSpec
CHECK_DEADLOCK FALSE
PROPERTY TraceAccepted
"""


PASSING_OUTPUT = """2 states generated, 2 distinct states found, 0 states left on queue.
<StepInc line 27, col 1 to line 32, col 17 of module CounterTrace>: 1:1
Model checking completed. No error has been found.
"""
EVENTS = [{"event": "Inc", "x": 1}]


def _write_smoke(spec_dir: Path) -> Path:
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "Counter.tla").write_text(SMOKE_SPEC, encoding="utf-8")
    (spec_dir / "CounterTrace.tla").write_text(SMOKE_TRACE_SPEC, encoding="utf-8")
    (spec_dir / "CounterTrace.cfg").write_text(SMOKE_TRACE_CFG, encoding="utf-8")
    return spec_dir


def _checker(stdout: str, exit_code: int = 0) -> list[str]:
    return [sys.executable, "-c", f"import sys; sys.stdout.write({stdout!r}); sys.exit({exit_code})", "{spec}"]


def test_to_tla_value_renders_supported_types() -> None:
    assert to_tla_value(None) == '"NONE"'
    assert to_tla_value(True) == "TRUE"
    assert to_tla_value(False) == "FALSE"
    assert to_tla_value(0) == "0"
    assert to_tla_value(-42) == "-42"
    assert to_tla_value('a\\b"c\nd\re\tf') == '"a\\\\b\\"c\\nd\\re\\tf"'
    assert to_tla_value([]) == "<<>>"
    assert to_tla_value([1, "x", True, None]) == '<<1, "x", TRUE, "NONE">>'
    assert to_tla_value({}) == "[x \\in {} |-> x]"
    assert to_tla_value({"_ok": 1, "nested": {"k_2": [False]}}) == "[_ok |-> 1, nested |-> [k_2 |-> <<FALSE>>]]"


@pytest.mark.parametrize("bad_value", [1.5, {1, 2}, object()])
def test_to_tla_value_rejects_unsupported_types(bad_value: object) -> None:
    with pytest.raises(TypeError, match="Unsupported trace value type"):
        to_tla_value(bad_value)


@pytest.mark.parametrize("bad_key", ["", "1abc", "job-1", "a b", "IF", "MODULE", "UNCHANGED", "WF_", 123])
def test_to_tla_value_rejects_invalid_or_keyword_record_fields(bad_key: object) -> None:
    with pytest.raises(ValueError, match="Invalid TLA\\+ record field"):
        to_tla_value({bad_key: 1})


def test_render_trace_data_module() -> None:
    rendered = render_trace_data_module([{"event": "Inc", "x": 1}, {"event": "Reset", "x": 0}])
    assert rendered == (
        "---- MODULE TraceData ----\n"
        "EXTENDS Integers, Sequences\n"
        "\n"
        "TraceLog == <<\n"
        '  [event |-> "Inc", x |-> 1],\n'
        '  [event |-> "Reset", x |-> 0]\n'
        ">>\n"
        "====\n"
    )


def test_parse_ndjson_skips_blank_lines() -> None:
    text = '\n{"event": "Inc", "x": 1}\n  \n{"event": "Reset", "x": 0}\n'
    assert _parse_ndjson(text, "t.ndjson") == [{"event": "Inc", "x": 1}, {"event": "Reset", "x": 0}]


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("\n   \n", "t.ndjson: trace contains no events"),
        ("[1, 2]\n", "t.ndjson:1: expected JSON object, got list"),
        ('{"event": "Inc"}\n{broken\n', "t.ndjson:2: invalid JSON"),
    ],
)
def test_parse_ndjson_rejects_bad_input(text: str, match: str) -> None:
    with pytest.raises(TraceValidationError, match=match):
        _parse_ndjson(text, "t.ndjson")


def test_load_ndjson_reads_file_and_reports_missing(tmp_path: Path) -> None:
    trace_file = tmp_path / "good.ndjson"
    trace_file.write_text('{"event": "Inc", "x": 1}\n', encoding="utf-8")
    assert load_ndjson(trace_file) == EVENTS
    with pytest.raises(TraceValidationError, match="missing.ndjson"):
        load_ndjson(tmp_path / "missing.ndjson")


@pytest.mark.parametrize(
    ("cfg", "accepted"),
    [
        (SMOKE_TRACE_CFG, True),
        ("SPECIFICATION TraceSpec\nPROPERTIES\n  Other\n  TraceAccepted \\* required\n", True),
        ("SPECIFICATION TraceSpec PROPERTY TraceAccepted\n", True),
        ("SPECIFICATION TraceSpec\n", False),
        ("SPECIFICATION Spec\n\\* PROPERTY TraceAccepted\n", False),
        ("INVARIANT TraceAccepted\n", False),
        ("PROPERTY Other\nINVARIANT Inv TraceAccepted\n", False),
    ],
)
def test_checks_trace_accepted(cfg: str, accepted: bool) -> None:
    assert _checks_trace_accepted(cfg) is accepted


@pytest.mark.parametrize(
    ("checker_cmd", "env_cmd", "expected"),
    [
        ("explicit {spec}", "env {spec}", "explicit {spec}"),
        (["explicit"], None, ["explicit"]),
        ([], "env {spec}", []),
        (None, "env {spec}", "env {spec}"),
        (None, None, None),
        (None, "  ", None),
        ("", "env {spec}", None),
    ],
)
def test_configured_checker_prefers_explicit_then_env(
    checker_cmd: str | list[str] | None, env_cmd: str | None, expected: str | list[str] | None
) -> None:
    assert _configured_checker(checker_cmd, env_cmd) == expected


def test_tlx_template_escapes_braces_in_binary_path() -> None:
    cmd = build_checker_cmd(_tlx_template("/cache/{x}/tlx"), spec="A.tla", cfg="A.cfg", metadir="/m")
    assert cmd == [
        "/cache/{x}/tlx", "check", "A.tla", "-tlc", "-config", "A.cfg",
        "-workers", "1", "-coverage", "1", "-metadir", "/m",
    ]


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("checker {spec} -config {cfg} -metadir {metadir}", ["checker", "A.tla", "-config", "A.cfg", "-metadir", "/a b/meta"]),
        ("checker '{metadir}'", ["checker", "/a b/meta"]),
        (["java", "-cp", "/opt/tla2tools.jar", "tlc2.TLC", "-config", "{cfg}", "{spec}"],
         ["java", "-cp", "/opt/tla2tools.jar", "tlc2.TLC", "-config", "A.cfg", "A.tla"]),
    ],
)
def test_build_checker_cmd_fills_placeholders(template: str | list[str], expected: list[str]) -> None:
    assert build_checker_cmd(template, spec="A.tla", cfg="A.cfg", metadir="/a b/meta") == expected


@pytest.mark.parametrize(
    ("template", "match"),
    [
        ("checker {unknown}", "Invalid checker command template"),
        ("checker {0}", "Invalid checker command template"),
        ('checker "unclosed', "Invalid checker command template"),
        ([], "Checker command is empty"),
        ("   ", "Checker command is empty"),
    ],
)
def test_build_checker_cmd_rejects_bad_templates(template: str | list[str], match: str) -> None:
    with pytest.raises(TraceValidationError, match=match):
        build_checker_cmd(template, spec="A.tla", cfg="A.cfg", metadir="/m")


def test_analyze_run_returns_coverage() -> None:
    assert _analyze_run("counter", 1, 0, PASSING_OUTPUT, "") == {"StepInc": 1}


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "match"),
    [
        (13, "", "Error: Temporal property TraceAccepted is violated.\n", "(?s)Temporal properties were violated.*TraceAccepted"),
        (12, "Error: Invariant Inv is violated.\n", "", "^TLA\\+ trace validation failed for counter \\(1 events\\)"),
        (13, "Error: Deadlock reached.\n", "", "^TLA\\+ trace validation failed"),
        (0, "2 states generated, 2 distinct states found, 0 states left on queue.\n", "", "trace validation failed"),
        (1, PASSING_OUTPUT, "boom", "(?s)trace validation failed.*boom"),
        (
            0,
            "0 states generated, 0 distinct states found, 0 states left on queue.\n"
            "Model checking completed. No error has been found.\n",
            "",
            "no reachable trace states",
        ),
    ],
)
def test_analyze_run_rejects_failed_or_vacuous_runs(returncode: int, stdout: str, stderr: str, match: str) -> None:
    with pytest.raises(TraceValidationError, match=match):
        _analyze_run("counter", 1, returncode, stdout, stderr)


def test_missing_actions_keeps_required_order() -> None:
    assert _missing_actions({"A": 1, "B": 0}, ["C", "B", "A"]) == ["C", "B"]


def test_parse_action_coverage() -> None:
    output = "\n".join([
        "Model checking completed. No error has been found.",
        "<StepInc line 27, col 1 to line 32, col 17 of module CounterTrace>: 2:5",
        "<StepReset line 33, col 1 to line 38, col 17 of module CounterTrace>: 3:1",
        "<StepInc line 40, col 1 to line 42, col 10 of module CounterTrace>: 1:1",
        "unrelated line",
    ])
    assert parse_action_coverage(output) == {"StepInc": 6, "StepReset": 3}


@pytest.mark.parametrize(
    ("layout", "match"),
    [
        ({}, "Unknown TLA\\+ spec path"),
        ({"Other.tla": ""}, "Expected exactly one \\*Trace.tla"),
        ({"ATrace.tla": "", "BTrace.tla": ""}, "Expected exactly one \\*Trace.tla"),
        ({"OnlyTrace.tla": ""}, "Missing trace config"),
        ({"OnlyTrace.tla": "", "OnlyTrace.cfg": "SPECIFICATION TraceSpec\n"}, "must check PROPERTY TraceAccepted"),
    ],
)
def test_rejects_unusable_trace_specs(tmp_path: Path, layout: dict[str, str], match: str) -> None:
    spec = tmp_path / "spec"
    if layout:
        spec.mkdir()
    for name, text in layout.items():
        (spec / name).write_text(text, encoding="utf-8")
    with pytest.raises(TraceValidationError, match=match):
        validate_traces(spec, [EVENTS], checker_cmd=_checker(PASSING_OUTPUT))


def test_accepts_trace_dir_or_trace_file(tmp_path: Path) -> None:
    spec_dir = _write_smoke(tmp_path / "counter")
    for spec in (spec_dir, spec_dir / "CounterTrace.tla"):
        assert validate_traces(spec, [EVENTS], checker_cmd=_checker(PASSING_OUTPUT)) == {"StepInc": 1}


def test_reads_checker_from_env_only_without_explicit_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec_dir = _write_smoke(tmp_path / "counter")
    monkeypatch.setenv("TLA_CHECKER_CMD", shlex.join(_checker(PASSING_OUTPUT)))
    assert validate_traces(spec_dir, [EVENTS]) == {"StepInc": 1}
    with pytest.raises(TraceValidationError, match="Checker executable not found"):
        validate_traces(spec_dir, [EVENTS], checker_cmd=["definitely-not-a-real-binary-xyz", "{spec}"])


@pytest.mark.parametrize(
    ("traces", "checker_cmd", "match"),
    [
        ([], _checker(PASSING_OUTPUT), "no traces supplied"),
        ([EVENTS, []], _checker(PASSING_OUTPUT), "trace contains no events"),
        ([EVENTS], _checker("Error: Temporal property TraceAccepted is violated.\n", 13), "Temporal properties were violated"),
        ([EVENTS], _checker(PASSING_OUTPUT), "missing required actions for counter: \\['StepReset'\\]"),
    ],
)
def test_reports_validation_failures(
    tmp_path: Path, traces: list[list[dict[str, object]]], checker_cmd: list[str], match: str
) -> None:
    spec_dir = _write_smoke(tmp_path / "counter")
    with pytest.raises(TraceValidationError, match=match):
        validate_traces(spec_dir, traces, require_actions=["StepInc", "StepReset"], checker_cmd=checker_cmd)


def test_custom_checker_execution_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec_dir = _write_smoke(tmp_path / "counter")
    record_path = tmp_path / "recorded.json"
    checker = tmp_path / "fake_checker.py"
    checker.write_text(
        f"""
import json, sys
from pathlib import Path

Path({str(record_path)!r}).write_text(json.dumps({{
    "argv": sys.argv[1:],
    "has_trace_data": Path("TraceData.tla").is_file(),
    "has_counter": Path("Counter.tla").is_file(),
    "trace_data": Path("TraceData.tla").read_text(encoding="utf-8"),
}}), encoding="utf-8")
print("4 states generated, 4 distinct states found, 0 states left on queue.")
print("<StepInc line 27, col 1 to line 32, col 17 of module CounterTrace>: 2:2")
print("<StepReset line 33, col 1 to line 38, col 17 of module CounterTrace>: 1:1")
print("Model checking completed. No error has been found.")
""",
        encoding="utf-8",
    )
    cmd_template = f"{shlex.quote(sys.executable)} {shlex.quote(str(checker))} {{spec}} {{cfg}} {{metadir}}"
    trace_file = tmp_path / "trace.ndjson"
    trace_file.write_text('{"event": "Inc", "x": 1}\n{"event": "Reset", "x": 0}\n', encoding="utf-8")

    hits = validate_traces(
        spec_dir,
        [load_ndjson(trace_file), load_ndjson(trace_file)],
        require_actions=["StepInc", "StepReset"],
        checker_cmd=cmd_template,
    )
    assert hits == {"StepInc": 4, "StepReset": 2}

    recorded = json.loads(record_path.read_text(encoding="utf-8"))
    assert recorded["argv"][:2] == ["CounterTrace.tla", "CounterTrace.cfg"]
    assert recorded["has_trace_data"] is True
    assert recorded["has_counter"] is True
    assert '[event |-> "Inc", x |-> 1]' in recorded["trace_data"]

    rc = main([str(spec_dir), str(trace_file), "--require-actions", "StepInc,StepReset", "--checker-cmd", cmd_template])
    assert rc == 0

    rc_missing = main([str(spec_dir), str(trace_file), "--require-actions", "StepMissing", "--checker-cmd", cmd_template])
    assert rc_missing == 1
    assert "StepMissing" in capsys.readouterr().err


def test_cli_reports_float_value_without_traceback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec_dir = _write_smoke(tmp_path / "counter")
    trace = tmp_path / "float.ndjson"
    trace.write_text('{"event": "Inc", "x": 1.5}\n', encoding="utf-8")
    rc = main([str(spec_dir), str(trace), "--checker-cmd", "true {spec}"])
    assert rc == 1
    assert "float" in capsys.readouterr().err
