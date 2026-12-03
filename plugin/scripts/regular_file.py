"""Open an operator-supplied or transcript file without ever blocking on it.

One choke point for "a read-only fd for a regular, non-symlink file, else None": a FIFO, a device or a link is
refused, never opened for a blocking read. Stdlib only, so a module that must not import a transcript reader
(the quota modules) can still use it. `transcript_iterator` re-exports `open_regular`.
"""

from __future__ import annotations

import errno
import os
import stat
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def _open_below(root: Path, path: Path) -> int:
    """A read-only fd for `path`, a file under `root`, opened one component at a time from `root` with
    O_NOFOLLOW at each step (`dir_fd`), so a directory swapped for a symlink after discovery is refused, not
    followed. `root` itself may be a link: it is the caller's own choice. Raises OSError (ELOOP, ENOTDIR,
    ENOENT) for a link or a missing part, ValueError for a `path` that is not strictly under `root`."""
    parts = path.relative_to(root).parts
    if not parts or ".." in parts:
        raise ValueError("not under the root")
    cloexec = getattr(os, "O_CLOEXEC", 0)
    held = os.open(root, os.O_RDONLY | os.O_DIRECTORY | cloexec)
    try:
        for part in parts[:-1]:
            step = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec, dir_fd=held)
            os.close(held)
            held = step
        return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec, dir_fd=held)
    finally:
        os.close(held)


def open_regular(path: Path, root: Path | None = None) -> int | None:
    """A read-only fd for a regular, non-symlink file, else None. Never blocks on a FIFO.

    O_NOFOLLOW covers only the last component. With `root` (the project directory a transcript was found
    under), no component below it may be a link either: the walk is made from `root` with `dir_fd`, so a parent
    directory swapped for a symlink between discovery and this open is refused too. Without `root` a symlinked
    parent is followed (the caller named the path and it holds no trusted base)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK) if root is None else _open_below(root, path)
    except (OSError, ValueError):
        return None
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            return fd
    except OSError:
        pass  # fstat failed: close the descriptor and refuse the file below
    os.close(fd)
    return None


def open_regular_fd(path: Path, *, follow: bool = True) -> int:
    """A read-only fd for a regular file, else an OSError: never blocks on a FIFO and never leaks a descriptor.

    For a maintenance tool that names the file itself and reports why it was refused (`open_regular` returns None
    and hides the reason). The open is `O_NONBLOCK` and the type is read from the opened descriptor, so a file
    swapped for a FIFO or a device between a listing and this open is refused, not waited on. A link to a
    regular file is followed unless `follow` is False (then ELOOP). A missing file is a FileNotFoundError, a directory
    an IsADirectoryError (as a plain open) and any other kind of file is an OSError with errno EINVAL."""
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags if follow else flags | os.O_NOFOLLOW)
    except OSError as error:
        # A socket (ENXIO), a device with no driver (ENXIO, ENODEV) or one that refuses opens: never a regular file.
        if error.errno in (errno.ENXIO, errno.ENODEV, errno.EOPNOTSUPP):
            raise OSError(errno.EINVAL, "not a regular file") from error
        raise
    try:
        mode = os.fstat(fd).st_mode
    except BaseException:
        os.close(fd)
        raise
    if not stat.S_ISREG(mode):
        os.close(fd)
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(errno.EISDIR, "is a directory")  # what a plain open of a directory says
        raise OSError(errno.EINVAL, "not a regular file")
    return fd


def open_regular_if_present(path: Path) -> int | None:
    """A read-only fd for a regular, non-symlink file; None when nothing is there, even when it vanished a moment
    ago (a missing file, or a parent that is not a directory); an OSError for anything else that is there (a link, a
    FIFO, a device, a directory). One open decides both, so a file removed between a look and the open is "missing"
    and never "not a regular file"."""
    try:
        return open_regular_fd(path, follow=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
