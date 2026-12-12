"""Atomic file writes: land in a sibling temp, rename into place."""

import contextlib
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO


class _StagedFile:
    """A sibling temp file being written before an atomic ``os.replace`` onto ``dst``."""

    __slots__ = ("_committed", "_dst", "file", "path")

    def __init__(self, file: IO[bytes], path: Path, dst: Path) -> None:
        self.file = file
        self.path = path
        self._dst = dst
        self._committed = False

    def commit(self) -> None:
        """Close the temp file and atomically replace ``dst`` with it."""
        self.file.close()
        os.replace(self.path, self._dst)
        self._committed = True


@contextlib.contextmanager
def staged_write(dst: Path) -> Iterator[_StagedFile]:
    """Open a sibling binary ``.tmp`` file for ``dst``; unlink on exit unless committed.

    Ensures ``dst.parent`` exists and creates the temp file in the same directory
    so ``os.replace`` never crosses filesystems (EXDEV). Call ``stage.commit()``
    once writing is complete to close the handle and rename onto ``dst``; any
    early return or exception (including ``KeyboardInterrupt``) closes and unlinks
    the temp file automatically.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    stage: _StagedFile | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=dst.name + ".",
            suffix=".tmp",
            dir=str(dst.parent),
            delete=False,
        ) as file_obj:
            tmp_path = Path(file_obj.name)
            stage = _StagedFile(file_obj, tmp_path, dst)
            yield stage
    finally:
        if tmp_path is not None and (stage is None or not stage._committed):
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def write_text(path: Path, payload: str) -> None:
    """Write ``payload`` as UTF-8 bytes to ``path``, never exposing a half-written file.

    Invariant: the bytes on disk are literally ``payload.encode("utf-8")`` with no
    newline translation — what lets a caller checksum the string instead of the file.
    """
    with staged_write(path) as stage:
        stage.file.write(payload.encode("utf-8"))
        stage.commit()


def copy(src: Path, dst: Path) -> None:
    """Copy ``src`` onto ``dst``, never exposing a half-written file.

    Takes the source's permission bits and nothing else. ``copymode`` rather than
    ``copystat`` for two reasons: a temp file's mtime must stay its own write time
    or ``cache.gc_orphan_tmp_files`` reads a live one as an orphan, and copying
    ``st_flags`` would stamp a quarantined or ``uchg`` import onto a cache file
    nothing can then unlink.
    """
    with staged_write(dst) as stage:
        with src.open("rb") as inp:
            shutil.copyfileobj(inp, stage.file)
        shutil.copymode(src, stage.path)
        stage.commit()
