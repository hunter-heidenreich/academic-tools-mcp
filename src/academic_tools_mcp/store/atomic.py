"""Atomic file writes: land in a sibling temp, rename into place."""

import contextlib
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any, AnyStr, Generic, Literal, overload


class StagedFile(Generic[AnyStr]):
    """A sibling temp file being written before an atomic ``os.replace`` onto ``dst``."""

    __slots__ = ("_committed", "_dst", "_stack", "file", "path")

    def __init__(
        self,
        file: IO[AnyStr],
        path: Path,
        dst: Path,
        stack: contextlib.ExitStack,
    ) -> None:
        """Bind the open temp handle, its path, the destination, and cleanup stack."""
        self.file: IO[AnyStr] = file
        self.path = path
        self._dst = dst
        self._stack = stack
        self._committed = False

    def commit(self) -> None:
        """Close the temp file and atomically replace ``dst`` with it."""
        self._stack.close()
        os.replace(self.path, self._dst)
        self._committed = True


@overload
def staged_write(
    dst: Path,
    *,
    mode: Literal["wb"] = "wb",
    encoding: None = None,
    newline: None = None,
) -> contextlib.AbstractContextManager[StagedFile[bytes]]: ...


@overload
def staged_write(
    dst: Path,
    *,
    mode: Literal["w"],
    encoding: str | None = None,
    newline: str | None = None,
) -> contextlib.AbstractContextManager[StagedFile[str]]: ...


@contextlib.contextmanager
def staged_write(
    dst: Path,
    *,
    mode: str = "wb",
    encoding: str | None = None,
    newline: str | None = None,
) -> Iterator[StagedFile[Any]]:
    """Open a sibling ``.tmp`` file for ``dst``; unlink it on exit unless committed.

    Ensures ``dst.parent`` exists and creates the temp file in the same directory
    so ``os.replace`` never crosses filesystems (EXDEV). Call ``stage.commit()``
    once writing is complete to close the handle and rename onto ``dst``; any
    early return or exception (including ``KeyboardInterrupt``) closes and unlinks
    the temp file automatically.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        file_obj: IO[Any] = stack.enter_context(
            tempfile.NamedTemporaryFile(
                mode=mode,
                encoding=encoding,
                newline=newline,
                prefix=dst.name + ".",
                suffix=".tmp",
                dir=str(dst.parent),
                delete=False,
            )
        )
        tmp_path = Path(file_obj.name)
        stage: StagedFile[Any] = StagedFile(file_obj, tmp_path, dst, stack)
        try:
            yield stage
        finally:
            if not stage._committed:
                stack.close()
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)


def write_text(path: Path, payload: str) -> None:
    r"""Write ``payload`` to ``path``, never exposing a half-written file.

    UTF-8 is hardcoded, not a parameter: readers decode UTF-8, so anything else
    writes a file the next read rejects.

    Invariant: the bytes on disk are exactly ``payload.encode("utf-8")`` — what
    lets a caller checksum the string instead of the file. ``newline=""`` holds
    it: the default translates ``\n`` to ``os.linesep``.
    """
    with staged_write(path, mode="w", encoding="utf-8", newline="") as stage:
        stage.file.write(payload)
        stage.commit()


def copy(src: Path, dst: Path) -> None:
    """Copy ``src`` onto ``dst``, never exposing a half-written file.

    Takes the source's permission bits and nothing else. ``copymode`` rather than
    ``copystat`` for two reasons: a temp file's mtime must stay its own write time
    or ``cache.gc_orphan_tmp_files`` reads a live one as an orphan, and copying
    ``st_flags`` would stamp a quarantined or ``uchg`` import onto a cache file
    nothing can then unlink.
    """
    with staged_write(dst, mode="wb") as stage:
        with src.open("rb") as inp:
            shutil.copyfileobj(inp, stage.file)
        shutil.copymode(src, stage.path)
        stage.commit()
