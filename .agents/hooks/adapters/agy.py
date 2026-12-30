"""Antigravity (`agy`) PostToolUse hook that runs ruff format and check on edited Python files."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def _resolve_target(payload: dict) -> Path | None:
    tc = payload.get("toolCall") or {}
    if str(tc.get("name") or "") not in {"write_file", "edit_file"}:
        return None
    raw_path = str((tc.get("args") or {}).get("Path") or "").strip()
    if not raw_path or not raw_path.endswith(".py"):
        return None
    cwd = Path(str(payload.get("cwd") or Path.cwd()))
    candidate = Path(raw_path)
    path = (candidate if candidate.is_absolute() else cwd / candidate).resolve()
    if not path.is_relative_to(REPO_ROOT.resolve()) or not path.is_file():
        return None
    return path


def main() -> int:
    """Format and lightly lint a just-edited Python file inside the repository."""
    uv_bin = shutil.which("uv")
    try:
        raw = sys.stdin.read()
        if uv_bin and raw.strip():
            target = _resolve_target(json.loads(raw))
            if target is not None:
                subprocess.run(  # noqa: S603
                    [uv_bin, "run", "ruff", "format", str(target)],
                    cwd=str(REPO_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
                # Keep F401 unfixed so imports added before first use survive mid-edit.
                subprocess.run(  # noqa: S603
                    [uv_bin, "run", "ruff", "check", "--fix", "--unfixable", "F401", str(target)],
                    cwd=str(REPO_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
    except Exception:  # noqa: BLE001, S110
        pass
    sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
