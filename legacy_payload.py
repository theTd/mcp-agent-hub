"""File list of the last Python portable edition, for tests of that edition's modules.

`desktop/portable/payload.txt` lists the Rust edition. Delete this file with the Python Hub.
"""
import subprocess
from pathlib import Path

from subprocess_no_window import hidden_window_kwargs

LEGACY_PAYLOAD = "24b02b427041813260c1fafa502f2a421ff3656a"  # 01e4e76:desktop/portable/payload.txt


def legacy_payload_entries() -> set[str]:
    """Read the pinned blob. A shallow clone lacks it: fetch the history first."""
    result = subprocess.run(["git", "cat-file", "blob", LEGACY_PAYLOAD], cwd=Path(__file__).parent,
                            capture_output=True, check=True, **hidden_window_kwargs())
    return set(result.stdout.decode("utf-8").split())
