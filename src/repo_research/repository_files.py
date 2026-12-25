"""Access repository files without following links in mutable POSIX trees."""

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

HAS_SAFE_OPEN = (
    os.name == "posix"
    and os.open in os.supports_dir_fd
    and os.scandir in os.supports_fd
    and hasattr(os, "O_NOFOLLOW")
)
DENIED = "Repository location is not allowed."


def require_safe_open() -> None:
    """HTTP must never use the trusted, static CLI fallback."""
    if not HAS_SAFE_OPEN:
        raise ValueError(DENIED)


def _check_static_path(path: Path) -> None:
    for component in (*reversed(path.parents), path):
        if component.name == ".." or component.is_symlink() or component.is_junction():
            raise OSError(DENIED)


@contextmanager
def scan_directory(path: Path) -> Iterator[int | Path]:
    if not HAS_SAFE_OPEN:
        _check_static_path(path)
        yield path
        return
    with directory(path) as fd:
        yield fd


@contextmanager
def directory(path: Path) -> Iterator[int]:
    """Reopen every component, including the selected repository itself."""
    path = path.absolute()
    if ".." in path.parts or "\x00" in str(path) or os.name != "posix":
        raise ValueError(DENIED)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_file(root: Path, path: Path) -> Iterator[BinaryIO]:
    """Only read regular files beneath root, checking the opened descriptor."""
    if not path.is_relative_to(root) or path == root or "\x00" in str(path):
        raise ValueError(DENIED)
    if not HAS_SAFE_OPEN:
        _check_static_path(path)
        if not stat.S_ISREG(path.stat().st_mode):
            raise OSError(DENIED)
        with path.open("rb") as source:
            yield source
        return
    with directory(path.parent) as parent:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
        fd = os.open(path.name, flags, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(DENIED)
            yield stream


def read_source(root: Path, path: Path) -> str:
    """Decode repository source with universal newlines."""
    with open_file(root, path) as stream:
        return stream.read().decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
