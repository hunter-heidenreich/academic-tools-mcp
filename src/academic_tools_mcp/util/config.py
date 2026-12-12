"""Environment configuration, loaded from ``.env`` without overriding exported env vars.

``ACADEMIC_TOOLS_ENV_FILE`` is authoritative when set (no fallback). Otherwise, the
first existing candidate wins:

1. :func:`project_root` ``/.env``
2. ``$PWD/.env``
3. ``$XDG_CONFIG_HOME`` (or ``~/.config``) ``/academic-tools-mcp/.env``
"""

import math
import os
from collections.abc import Callable
from pathlib import Path
from typing import Literal, TypeVar

from dotenv import load_dotenv


def get(key: str) -> str | None:
    """Return a stripped environment variable value, or ``None`` if unset or blank."""
    return (os.environ.get(key) or "").strip() or None


# The spellings of "on" an operator may reasonably use in a shell or a .env.
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def flag(key: str) -> bool:
    """Return whether ``key`` is set to a truthy value (``1``, ``true``, ``yes``, ``on``)."""
    return (get(key) or "").lower() in _TRUE_VALUES


# The spellings of "off" for a setting whose point is a limit — _TRUE_VALUES' numeric sibling.
_DISABLE_VALUES = frozenset({"none", "off", "disabled", "0"})

_Number = TypeVar("_Number", int, float)


def number(
    key: str,
    default: _Number,
    *,
    cast: Callable[[str], _Number],
    on_nonpositive: Literal["default", "disable"],
) -> _Number | None:
    """Resolve a numeric setting that can be disabled via ``_DISABLE_VALUES``.

    Returns the parsed positive value, ``None`` when disabled, or ``default`` when
    unset, unparseable, or non-finite. ``on_nonpositive`` controls whether parsed
    values ``<= 0`` fall back to ``default`` or disable (``None``).
    """
    raw = get(key)
    if raw is None:
        return default
    raw = raw.lower()
    if raw in _DISABLE_VALUES:
        return None
    try:
        value = cast(raw)
    except ValueError:
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    if value > 0:
        return value
    return None if on_nonpositive == "disable" else default


def project_root() -> Path:
    """Locate the directory holding ``src/`` by package name (depth-independent)."""
    package = __name__.split(".", 1)[0]
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.name == package:
            return parent.parent.parent  # <package>/ -> src/ -> project root
    raise RuntimeError(f"{here} is not inside a directory named {package!r}")


def _candidate_env_paths() -> list[Path]:
    """Ordered ``.env`` locations to try. See the module docstring."""
    explicit = get("ACADEMIC_TOOLS_ENV_FILE")
    builders: list[Callable[[], Path]]
    if explicit:
        builders = [lambda: Path(explicit).expanduser()]
    else:
        xdg = get("XDG_CONFIG_HOME")
        builders = [
            lambda: project_root() / ".env",
            lambda: Path.cwd() / ".env",
            lambda: (
                (Path(xdg).expanduser() if xdg else Path.home() / ".config")
                / "academic-tools-mcp"
                / ".env"
            ),
        ]

    candidates: list[Path] = []
    for build in builders:
        try:
            candidates.append(build())
        except (OSError, RuntimeError):
            # Invariant: no candidate may abort the import. RuntimeError from
            # project_root() or an unresolvable home, OSError from a deleted cwd.
            continue
    return candidates


def _load_env() -> Path | None:
    """Load the first ``.env`` that exists. Returns the path used, or ``None``."""
    for path in _candidate_env_paths():
        try:
            if path.is_file():
                load_dotenv(path)
                return path
        except (OSError, UnicodeDecodeError):
            # Same invariant: an unreadable candidate (permissions, dangling symlink) or a
            # non-UTF-8 one — UnicodeDecodeError is not an OSError and escapes load_dotenv.
            continue
    return None


# Resolved once at import; read by stats.snapshot so an operator can see which file won.
ENV_FILE: Path | None = _load_env()
