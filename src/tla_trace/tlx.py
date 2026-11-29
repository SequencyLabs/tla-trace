"""Build the pinned TLX release once and share its executable across checks."""

from __future__ import annotations

import fcntl
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REVISION = "e5dffafd5419e069ccd854d7aa674d18631eea15"


def cached_binary() -> Path:
    cache = Path(os.environ.get("TLA_CACHE_DIR", Path.home() / ".cache" / "tla")).resolve()
    return cache / f"{sys.platform}-{platform.machine()}" / REVISION / "tlx"


def should_skip_trace() -> bool:
    if os.environ.get("TLA_TRACE_REQUIRED") == "1" or os.environ.get("TLA_CHECKER_CMD"):
        return False
    return not (cached_binary().is_file() or shutil.which("cargo"))


def ensure_tlx() -> Path:
    binary = cached_binary()
    if binary.is_file():
        return binary
    if not shutil.which("cargo"):
        raise FileNotFoundError("cargo (install Cargo or pass --checker-cmd / TLA_CHECKER_CMD)")
    binary.parent.mkdir(parents=True, exist_ok=True)
    with binary.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if binary.is_file():
            return binary
        with tempfile.TemporaryDirectory(dir=binary.parent) as staging:
            subprocess.run(
                [
                    "cargo", "install", "--locked", "--git", "https://github.com/tlaplus-x/tlx",
                    "--rev", REVISION, "--root", staging, "tlx",
                ],
                cwd=Path(__file__).resolve().parent,
                env=os.environ | {"CARGO_PROFILE_RELEASE_STRIP": "symbols"},
                stdout=sys.stderr,
                check=True,
            )
            (Path(staging) / "bin" / "tlx").replace(binary)
    return binary


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--check"]:
        return 1 if should_skip_trace() else 0
    print(ensure_tlx())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
