# tla-trace

This repository is a read-only mirror from our internal codebase. We monitor issues, but we do not accept pull requests here.

`tla-trace` validates NDJSON execution traces against TLA+ specifications with any TLC-compatible checker. It requires Python 3.10 or newer and has zero runtime dependencies.

## Install

```sh
pip install tla-trace
```

## Usage

Each line in a trace file is one JSON object. `tla-trace` writes `TraceData.tla` (`TraceLog`), runs the checker, and verifies that the search completes without errors.

```sh
tla-trace counter run1.ndjson run2.ndjson --require-actions StepInc,StepReset
```

JSON mapping:
- `null` -> `"NONE"`
- `true` / `false` -> `TRUE` / `FALSE`
- integers -> TLA+ integers (floats fail)
- strings -> escaped TLA+ strings
- arrays -> `<<...>>`
- objects -> `[k |-> v]` (`[x \in {} |-> x]` when empty)

## Model checkers

Pass a command template with `--checker-cmd` or `TLA_CHECKER_CMD`. Supported placeholders: `{spec}`, `{cfg}`, `{metadir}`.

TLX (default; builds a pinned `tlx` binary with Cargo if no checker is set):

```sh
tla-trace counter trace.ndjson \
  --checker-cmd "tlx check {spec} -tlc -config {cfg} -workers 1 -coverage 1 -metadir {metadir}"
```

Everystate:

```sh
export TLA_CHECKER_CMD="everystate check {spec} -config {cfg} -workers 1 -coverage 1 -metadir {metadir}"
tla-trace counter trace.ndjson --require-actions StepInc,StepReset
```

Java TLC:

```sh
tla-trace counter trace.ndjson \
  --checker-cmd "java -cp /path/to/tla2tools.jar tlc2.TLC -config {cfg} -workers 1 -coverage 1 -metadir {metadir} {spec}"
```

## Python API

```python
from pathlib import Path
from tla_trace import validate_trace_events, validate_traces

events = [{"event": "Inc", "x": 1}, {"event": "Reset", "x": 0}]
hits = validate_trace_events(Path("counter"), events)
validate_traces(Path("counter"), [events], require_actions=["StepInc", "StepReset"])
```

## License

Dual-licensed under [MIT](LICENSE-MIT) and [Apache-2.0](LICENSE-APACHE).
