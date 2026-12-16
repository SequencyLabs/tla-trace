# tla-trace

This repository is a read-only mirror from our internal codebase. We monitor issues, but we do not accept pull requests here.

`tla-trace` validates NDJSON execution traces against TLA+ specifications with any TLC-compatible checker. It requires Python 3.10 or newer and has zero Python runtime dependencies.

Install with `pip install tla-trace`. On POSIX the default checker builds TLX with Cargo on first use.

## Example spec

The spec path is a directory holding exactly one `*Trace.tla`, or that file itself. Its `.cfg` must check `PROPERTY TraceAccepted`, a property that holds once the whole `TraceLog` is consumed, so a diverging trace cannot stop early and pass.

`counter/CounterTrace.tla`:

```tla
---- MODULE CounterTrace ----
EXTENDS Integers, Sequences, TraceData
VARIABLES x, idx

Init == x = 0 /\ idx = 1
StepInc == idx <= Len(TraceLog) /\ TraceLog[idx].event = "Inc" /\ x' = x + 1 /\ x' = TraceLog[idx].x /\ idx' = idx + 1
StepReset == idx <= Len(TraceLog) /\ TraceLog[idx].event = "Reset" /\ x' = 0 /\ x' = TraceLog[idx].x /\ idx' = idx + 1
TraceDone == idx > Len(TraceLog) /\ UNCHANGED <<x, idx>>
Next == StepInc \/ StepReset \/ TraceDone
TraceSpec == Init /\ [][Next]_<<x, idx>> /\ WF_<<x, idx>>(Next)
TraceAccepted == <>(idx > Len(TraceLog))
====
```

`counter/CounterTrace.cfg`:

```
SPECIFICATION TraceSpec
PROPERTY TraceAccepted
```

Run `tla-trace counter run1.ndjson --require-actions StepInc,StepReset` with one JSON object per line.
Use integers for numbers. JSON null maps to the string "NONE".

## Model checkers

Pass a command template with `--checker-cmd` or `TLA_CHECKER_CMD`. Placeholders: `{spec}`, `{cfg}`, `{metadir}`.

## License

Dual-licensed under [MIT](LICENSE-MIT) and [Apache-2.0](LICENSE-APACHE).
