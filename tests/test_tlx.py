from __future__ import annotations

from pathlib import Path

import pytest
from tla_trace.tlx import REVISION, _binary_path, _install_cmd, _skip_trace


def test_binary_path_uses_cache_dir_or_home() -> None:
    assert _binary_path("/cache", Path("/home/u"), "linux", "x86_64") == Path(f"/cache/linux-x86_64/{REVISION}/tlx")
    assert _binary_path(None, Path("/home/u"), "darwin", "arm64") == Path(
        f"/home/u/.cache/tla/darwin-arm64/{REVISION}/tlx"
    )


@pytest.mark.parametrize(
    ("env", "binary_present", "cargo_present", "skip"),
    [
        ({}, False, False, True),
        ({}, True, False, False),
        ({}, False, True, False),
        ({"TLA_TRACE_REQUIRED": "1"}, False, False, False),
        ({"TLA_TRACE_REQUIRED": "0"}, False, False, True),
        ({"TLA_CHECKER_CMD": "tlc {spec}"}, False, False, False),
        ({"TLA_CHECKER_CMD": ""}, False, False, True),
    ],
)
def test_skip_trace_only_without_any_checker(
    env: dict[str, str], binary_present: bool, cargo_present: bool, skip: bool
) -> None:
    assert _skip_trace(env, binary_present=binary_present, cargo_present=cargo_present) is skip


def test_install_cmd_pins_revision_into_root() -> None:
    cmd = _install_cmd("/stage")
    assert cmd[:2] == ["cargo", "install"]
    assert cmd[cmd.index("--rev") + 1] == REVISION
    assert cmd[cmd.index("--root") + 1] == "/stage"
