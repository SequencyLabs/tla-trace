"""Validate NDJSON execution traces against TLA+ specifications."""

from tla_trace.validator import (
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

__all__ = [
    "TraceValidationError",
    "build_checker_cmd",
    "find_trace_spec",
    "load_ndjson",
    "main",
    "parse_action_coverage",
    "render_trace_data_module",
    "to_tla_value",
    "validate_trace_events",
    "validate_trace_files",
    "validate_traces",
]
