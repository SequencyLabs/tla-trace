from __future__ import annotations

import fcntl
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

REVISION = "e5dffafd5419e069ccd854d7aa674d18631eea15"


def _binary_path(cache_dir: str | None, home: Path, system: str, machine: str) -> Path:
    cache = home / ".cache" / "tla" if cache_dir is None else Path(cache_dir)
    return cache / f"{system}-{machine}" / REVISION / "tlx"


def _skip_trace(env: Mapping[str, str], *, binary_present: bool, cargo_present: bool) -> bool:
    if env.get("TLA_TRACE_REQUIRED") == "1" or env.get("TLA_CHECKER_CMD"):
        return False
    return not (binary_present or cargo_present)


def _install_cmd(root: str) -> list[str]:
    return [
        "cargo", "install", "--locked", "--git", "https://github.com/tlaplus-x/tlx",
        "--rev", REVISION, "--root", root, "tlx",
    ]


def cached_binary() -> Path:
    return _binary_path(os.environ.get("TLA_CACHE_DIR"), Path.home(), sys.platform, platform.machine()).resolve()


def should_skip_trace() -> bool:
    return _skip_trace(
        os.environ, binary_present=cached_binary().is_file(), cargo_present=shutil.which("cargo") is not None
    )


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
                _install_cmd(staging),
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
