"""Unit and integration tests for tla_trace."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import pytest
from tla_trace import (
    TraceValidationError,
    build_checker_cmd,
    find_trace_spec,
    load_ndjson,
    main,
    parse_action_coverage,
    render_trace_data_module,
    to_tla_value,
    validate_trace_events,
    validate_trace_files,
    validate_traces,
)
from tla_trace.tlx import should_skip_trace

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


def _write_smoke(spec_dir: Path) -> tuple[Path, Path, Path]:
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "Counter.tla").write_text(SMOKE_SPEC, encoding="utf-8")
    trace_tla = spec_dir / "CounterTrace.tla"
    trace_cfg = spec_dir / "CounterTrace.cfg"
    trace_tla.write_text(SMOKE_TRACE_SPEC, encoding="utf-8")
    trace_cfg.write_text(SMOKE_TRACE_CFG, encoding="utf-8")
    return spec_dir, trace_tla, trace_cfg


def _write_fake_checker(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake_checker.py"
    script.write_text(body, encoding="utf-8")
    return script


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


def test_load_ndjson_valid_and_errors(tmp_path: Path) -> None:
    trace_file = tmp_path / "good.ndjson"
    trace_file.write_text('\n{"event": "Inc", "x": 1}\n  \n{"event": "Reset", "x": 0}\n', encoding="utf-8")
    assert load_ndjson(trace_file) == [{"event": "Inc", "x": 1}, {"event": "Reset", "x": 0}]

    empty_file = tmp_path / "empty.ndjson"
    empty_file.write_text("\n   \n", encoding="utf-8")
    with pytest.raises(TraceValidationError, match="no events"):
        load_ndjson(empty_file)

    non_object = tmp_path / "list.ndjson"
    non_object.write_text("[1, 2]\n", encoding="utf-8")
    with pytest.raises(TraceValidationError, match="list.ndjson:1: expected JSON object"):
        load_ndjson(non_object)

    bad_json = tmp_path / "bad.ndjson"
    bad_json.write_text('{"event": "Inc"}\n{broken\n', encoding="utf-8")
    with pytest.raises(TraceValidationError, match="bad.ndjson:2: invalid JSON"):
        load_ndjson(bad_json)

    with pytest.raises(TraceValidationError, match="missing.ndjson"):
        load_ndjson(tmp_path / "missing.ndjson")


def test_parse_action_coverage() -> None:
    output = "\n".join([
        "Model checking completed. No error has been found.",
        "<StepInc line 27, col 1 to line 32, col 17 of module CounterTrace>: 2:5",
        "<StepReset line 33, col 1 to line 38, col 17 of module CounterTrace>: 3:1",
        "<StepInc line 40, col 1 to line 42, col 10 of module CounterTrace>: 1:1",
        "unrelated line",
    ])
    assert parse_action_coverage(output) == {"StepInc": 6, "StepReset": 3}


def test_find_trace_spec_variants(tmp_path: Path) -> None:
    spec_dir, trace_tla, trace_cfg = _write_smoke(tmp_path / "counter")
    assert find_trace_spec(spec_dir) == (spec_dir, trace_tla, trace_cfg)
    assert find_trace_spec(trace_tla) == (spec_dir, trace_tla, trace_cfg)

    with pytest.raises(TraceValidationError, match="Unknown TLA\\+ spec path"):
        find_trace_spec(tmp_path / "missing")

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(TraceValidationError, match="Expected exactly one \\*Trace.tla"):
        find_trace_spec(empty_dir)

    dup_dir = tmp_path / "dup"
    dup_dir.mkdir()
    (dup_dir / "ATrace.tla").write_text("", encoding="utf-8")
    (dup_dir / "BTrace.tla").write_text("", encoding="utf-8")
    with pytest.raises(TraceValidationError, match="Expected exactly one \\*Trace.tla"):
        find_trace_spec(dup_dir)

    no_cfg = tmp_path / "nocfg"
    no_cfg.mkdir()
    (no_cfg / "OnlyTrace.tla").write_text("", encoding="utf-8")
    with pytest.raises(TraceValidationError, match="Missing trace config"):
        find_trace_spec(no_cfg)


def test_build_checker_cmd_placeholders_env_and_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    metadir = tmp_path / "dir with spaces" / "meta"
    cmd = build_checker_cmd(
        "everystate check {spec} -config {cfg} -metadir {metadir}",
        spec="CounterTrace.tla",
        cfg="CounterTrace.cfg",
        metadir=metadir,
    )
    assert cmd == ["everystate", "check", "CounterTrace.tla", "-config", "CounterTrace.cfg", "-metadir", str(metadir)]

    seq_cmd = build_checker_cmd(
        ["java", "-cp", "/opt/tla2tools.jar", "tlc2.TLC", "-config", "{cfg}", "{spec}"],
        spec="CounterTrace.tla",
        cfg="CounterTrace.cfg",
        metadir=metadir,
    )
    assert seq_cmd == ["java", "-cp", "/opt/tla2tools.jar", "tlc2.TLC", "-config", "CounterTrace.cfg", "CounterTrace.tla"]

    monkeypatch.setenv("TLA_CHECKER_CMD", "custom-checker {spec} {cfg} {metadir}")
    env_cmd = build_checker_cmd(None, spec="A.tla", cfg="A.cfg", metadir=metadir)
    assert env_cmd == ["custom-checker", "A.tla", "A.cfg", str(metadir)]

    override_cmd = build_checker_cmd(["override", "{spec}"], spec="A.tla", cfg="A.cfg", metadir=metadir)
    assert override_cmd == ["override", "A.tla"]

    with pytest.raises(TraceValidationError, match="Invalid checker command template"):
        build_checker_cmd("checker {unknown}", spec="A.tla", cfg="A.cfg", metadir=metadir)

    with pytest.raises(TraceValidationError, match="Invalid checker command template"):
        build_checker_cmd('checker "unclosed', spec="A.tla", cfg="A.cfg", metadir=metadir)

    with pytest.raises(TraceValidationError, match="Checker command is empty"):
        build_checker_cmd([], spec="A.tla", cfg="A.cfg", metadir=metadir)


def test_custom_checker_execution_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec_dir, _, _ = _write_smoke(tmp_path / "counter")
    record_path = tmp_path / "recorded.json"
    checker = _write_fake_checker(
        tmp_path,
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
    )
    cmd_template = f"{shlex.quote(sys.executable)} {shlex.quote(str(checker))} {{spec}} {{cfg}} {{metadir}}"
    trace_file = tmp_path / "trace.ndjson"
    trace_file.write_text('{"event": "Inc", "x": 1}\n{"event": "Reset", "x": 0}\n', encoding="utf-8")

    hits = validate_trace_files(
        spec_dir,
        [trace_file],
        require_actions=["StepInc", "StepReset"],
        checker_cmd=cmd_template,
    )
    assert hits == {"StepInc": 2, "StepReset": 1}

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


def test_error_reporting_for_checker_failures(tmp_path: Path) -> None:
    spec_dir, _, _ = _write_smoke(tmp_path / "counter")
    events = [{"event": "Inc", "x": 1}]

    with pytest.raises(TraceValidationError, match="no events"):
        validate_trace_events(spec_dir, [])

    with pytest.raises(TraceValidationError, match="no traces supplied"):
        validate_traces(spec_dir, [])

    with pytest.raises(TraceValidationError, match="Checker executable not found"):
        validate_trace_events(spec_dir, events, checker_cmd=["definitely-not-a-real-binary-xyz", "{spec}"])

    temporal_fail = _write_fake_checker(
        tmp_path,
        """
import sys
print("Error: Temporal property TraceAccepted is violated.")
sys.exit(13)
""",
    )
    with pytest.raises(TraceValidationError, match="Temporal properties were violated"):
        validate_trace_events(spec_dir, events, checker_cmd=[sys.executable, str(temporal_fail), "{spec}"])

    vacuous = _write_fake_checker(
        tmp_path,
        """
print("0 states generated, 0 distinct states found, 0 states left on queue.")
print("Model checking completed. No error has been found.")
""",
    )
    with pytest.raises(TraceValidationError, match="no reachable trace states"):
        validate_trace_events(spec_dir, events, checker_cmd=[sys.executable, str(vacuous), "{spec}"])


def test_real_tlx_accepts_valid_and_rejects_invalid_traces(tmp_path: Path) -> None:
    if should_skip_trace():
        pytest.skip("the pinned TLX checker needs Cargo for its first build")
    spec_dir, trace_tla, trace_cfg = _write_smoke(tmp_path / "counter")
    hits = validate_trace_events(
        spec_dir,
        [
            {"event": "Inc", "x": 1},
            {"event": "Inc", "x": 2},
            {"event": "Reset", "x": 0},
        ],
    )
    assert hits["StepInc"] >= 2
    assert hits["StepReset"] >= 1

    with pytest.raises(TraceValidationError):
        validate_trace_events(spec_dir, [{"event": "Reset", "x": 0}])

    with pytest.raises(TraceValidationError):
        validate_trace_events(spec_dir, [{"event": "Inc", "x": 99}])

    with trace_cfg.open("a", encoding="utf-8") as cfg:
        cfg.write("CONSTRAINT PastInitial\n")
    with pytest.raises(TraceValidationError, match="no reachable trace states"):
        validate_trace_events(spec_dir, [{"event": "Inc", "x": 1}], trace_tla=trace_tla, trace_cfg=trace_cfg)


def test_cli_reports_float_value_without_traceback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec_dir, _, _ = _write_smoke(tmp_path / "counter")
    trace = tmp_path / "float.ndjson"
    trace.write_text('{"event": "Inc", "x": 1.5}\n', encoding="utf-8")
    rc = main([str(spec_dir), str(trace), "--checker-cmd", "true {spec}"])
    assert rc == 1
    assert "float" in capsys.readouterr().err


def test_trace_cfg_must_include_property_trace_accepted(tmp_path: Path) -> None:
    spec_dir, trace_tla, trace_cfg = _write_smoke(tmp_path / "counter")
    checker = _write_fake_checker(
        tmp_path,
        """
print("2 states generated, 2 distinct states found, 0 states left on queue.")
print("<StepInc line 27, col 1 to line 32, col 17 of module CounterTrace>: 1:1")
print("Model checking completed. No error has been found.")
""",
    )
    cmd = [sys.executable, str(checker), "{spec}"]

    trace_cfg.write_text("SPECIFICATION TraceSpec\nCHECK_DEADLOCK FALSE\n", encoding="utf-8")
    with pytest.raises(TraceValidationError, match="PROPERTY TraceAccepted"):
        validate_trace_events(spec_dir, [{"event": "Inc", "x": 1}], trace_tla=trace_tla, trace_cfg=trace_cfg, checker_cmd=cmd)

    trace_cfg.write_text(
        "SPECIFICATION TraceSpec\nCHECK_DEADLOCK FALSE\n\\* PROPERTY TraceAccepted\n",
        encoding="utf-8",
    )
    with pytest.raises(TraceValidationError, match="PROPERTY TraceAccepted"):
        validate_trace_events(spec_dir, [{"event": "Inc", "x": 1}], trace_tla=trace_tla, trace_cfg=trace_cfg, checker_cmd=cmd)

    trace_cfg.write_text(
        "SPECIFICATION TraceSpec\nCHECK_DEADLOCK FALSE\nPROPERTIES\n  TraceAccepted\n",
        encoding="utf-8",
    )
    assert validate_trace_events(
        spec_dir, [{"event": "Inc", "x": 1}], trace_tla=trace_tla, trace_cfg=trace_cfg, checker_cmd=cmd
    ) == {"StepInc": 1}
