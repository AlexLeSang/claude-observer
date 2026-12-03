"""The doctor's bug-report excerpt pipeline.

    build_excerpt(capture, home, lines=10, out=None, keep=False, checks=(), content_check=...)

1. A private work directory (`tempfile.mkdtemp`, mode 0700, owned by us, outside the project).
2. A bounded copy of the live capture's tail into a 0600 file there: the last `MAX_COPY_LINES` lines of at most the
   last `MAX_COPY_BYTES` bytes, from a line boundary (a torn first line is cut off, not a finding). The live file is
   opened read-only and never written, renamed or listed beside. The range is fixed by one `fstat`; it is read
   twice and the two reads must be equal, and afterwards the path must still name the same file (device and inode)
   that is not smaller: a rotation, a scrub or a truncation during the copy refuses (the scrub's own size check
   runs on the COPY, which nobody writes, so it cannot guard the live file; this does).
3. `scrub_capture` on the copy through its API. Any exception or any unscrubbed line refuses; blanked (torn) lines
   are reported.
4. The content check on the scrubbed copy; any result but `ok` refuses.
5. The allowlist projection (`excerpt_project`): the excerpt holds no free text, by construction (see there).
6. `doctor-excerpt.md`, mode 0600, written under a temporary name, synced, then linked into place without
   clobbering (`--out` never overwrites). Printed text is the path, never the excerpt, unless `--show`.
7. The work directory is removed on every exit path (an exception, SIGTERM, SIGHUP) unless `--keep` AND the run
   succeeded; a refused run never keeps a copy. The pseudonym map is never written.

Every refusal is an `ExcerptRefused` with a level and a reason made of constants and counts, never a value read
from the capture and never an exception's message.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

import excerpt_project as ep
import scrub_capture as sc

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from types import FrameType

MAX_COPY_LINES = 2000
MAX_COPY_BYTES = 4 * 1024 * 1024
COPY_NAME = "capture-copy.jsonl"
EXCERPT_NAME = "doctor-excerpt.md"
WORK_PREFIX = "usage-observer-doctor-work-"
OUT_PREFIX = "usage-observer-doctor-"
STALE_SECONDS = 24 * 60 * 60
OURS = re.compile(re.escape(OUT_PREFIX) + r"(work-)?[a-z0-9_]{8}", re.ASCII)  # tempfile.mkdtemp's own suffix
READ_CHUNK = 1024 * 1024
DEFAULT_LINES = 10
PRINTABLE = re.compile(r"[\x20-\x7e\n]*", re.ASCII)
LINE_OK = re.compile(r"[\x20-\x7e]*", re.ASCII)

CAVEATS = (
    (
        "The scrub finds key-style spellings only. Known gaps: base64 and other encodings, a name followed by a tab, "
        "camelCase, XML-style tags, typographic quotes and colon look-alikes. Free text is not understood."
    ),
    (
        "This excerpt is built from a fixed list of fields (numbers, booleans, fixed sets, model and version strings "
        "that matched a pattern, and numbered stand-ins such as skill-1 for names). That is a design, not a guarantee."
    ),
    (
        "OpenTelemetry mirror records (the per-request events) are dropped whole, so the excerpt has no per-request "
        "events. Records of a kind this version does not list are dropped and counted."
    ),
    "Time values are cut to the minute. The stand-in numbers are valid within this file only.",
    "Read the excerpt before you paste it.",
)


class ExcerptRefused(Exception):  # noqa: N818  (a refusal, not an error: the name is the contract)
    """No excerpt. `level` is `fail` (the content is not acceptable), `unknown` (the capture could not be read or
    changed under us) or `info` (nothing to excerpt). `reason` holds constants and counts only."""

    def __init__(self, level: str, reason: str) -> None:
        super().__init__(reason)
        self.level = level
        self.reason = reason


@dataclass(frozen=True)
class Built:
    path: Path
    text: str
    kept_dir: Path | None  # the work directory, only with --keep
    note: str  # counts of what was copied and dropped; constants and numbers only


# ---- private directories ------------------------------------------------------------------------------------------


def _inside(path: str, parent: str) -> bool:
    try:
        return os.path.commonpath([path, parent]) == parent
    except ValueError:  # another drive, or a mix of absolute and relative
        return False


def make_private_dir(home: Path, prefix: str) -> Path:
    """A new directory, 0700, ours, whose real path is outside the project. Removed again if any check fails."""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        info = os.lstat(path)
        if (
            os.name == "posix"
            and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_mode & 0o700 != 0o700
        ):
            # mkdtemp asks for 0700 and the umask takes bits off: a strict one (0377) leaves 0400, a directory we cannot
            # use. Only missing owner bits are put back; a directory that is open to others is still refused below.
            path.chmod(0o700)
            info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            raise ExcerptRefused("fail", "the temporary directory is not a directory")  # noqa: TRY301 - the except below cleans up and re-raises
        if os.name == "posix" and (stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid()):
            raise ExcerptRefused("fail", "the temporary directory is not private (mode 0700, ours)")  # noqa: TRY301 - the except below cleans up and re-raises
        if _inside(os.path.realpath(path), os.path.realpath(home)):
            raise ExcerptRefused("fail", "the temporary directory is inside the project: set TMPDIR elsewhere")  # noqa: TRY301 - the except below cleans up and re-raises
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return path


def sweep_stale(now: float | None = None) -> int:
    """Remove our own leftovers in the temp directory older than a day: `usage-observer-doctor-work-*` (a killed run's
    unprojected copy) and `usage-observer-doctor-*` (earlier excerpt directories and kept work directories). Only a
    real directory (never a link) with exactly our name shape, owned by this user. Returns how many were removed;
    never raises."""
    removed = 0
    cutoff = (time.time() if now is None else now) - STALE_SECONDS
    try:
        entries = list(os.scandir(tempfile.gettempdir()))
    except OSError:
        return 0
    for entry in entries:
        if not OURS.fullmatch(entry.name):
            continue
        try:
            info = os.lstat(entry.path)
            if not stat.S_ISDIR(info.st_mode) or info.st_mtime >= cutoff:
                continue
            if os.name == "posix" and info.st_uid != os.getuid():
                continue
            shutil.rmtree(entry.path)  # refuses a link at the top; never follows one inside
            removed += 1
        except OSError:
            continue  # entry vanished or is not ours to remove: leave it, count only removals
    return removed


def open_work_dir(path: Path) -> int:
    """A descriptor for the work directory just made: every later create and remove goes through it, so a rename and a
    link put in the directory's place cannot redirect a write. Refuses anything but a real directory of ours."""
    fd = os.open(
        path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or (os.name == "posix" and info.st_uid != os.getuid()):
            raise ExcerptRefused("fail", "the temporary directory is not ours")  # noqa: TRY301 - the except below cleans up and re-raises
    except BaseException:
        os.close(fd)
        raise
    return fd


def same_dir(path: Path, fd: int) -> bool:
    """Whether `path` still names the directory `fd` holds (same device and inode; a link never does)."""
    try:
        now = os.lstat(path)
        held = os.fstat(fd)
    except OSError:
        return False
    return (now.st_dev, now.st_ino) == (held.st_dev, held.st_ino)  # lstat: a link has an inode of its own


def _remove_work(path: Path, fd: int) -> bool:
    """Remove the work directory's files through the descriptor, then the directory by its name only if the name still
    is that directory. False when something is left: the directory itself (renamed away or replaced) or a file."""
    ok = True
    try:
        for name in os.listdir(fd):
            try:
                os.unlink(name, dir_fd=fd)
            except OSError:  # noqa: PERF203 - one failed unlink must not stop the others
                ok = False
    except OSError:
        return False
    if not same_dir(path, fd):
        return False
    try:
        path.rmdir()
    except OSError:
        return False
    return ok


def _remove_tree(path: Path | None) -> bool:
    """Remove a directory this run made; False when it could not be removed. A directory that is already gone is
    removed."""
    if path is None:
        return True
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


# ---- the bounded, checked copy -----------------------------------------------------------------------------------


def _read_range(fd: int, start: int, end: int) -> bytes:
    chunks: list[bytes] = []
    at = start
    while at < end:
        chunk = os.pread(fd, min(READ_CHUNK, end - at), at)
        if not chunk:
            raise ExcerptRefused("unknown", "the capture got shorter while it was copied: run the doctor again")
        chunks.append(chunk)
        at += len(chunk)
    return b"".join(chunks)


def read_tail(capture: Path, on_read: Callable[[], None] | None = None) -> bytes:
    """The capture's last lines, from a line boundary, as one bytes object (see the module doc for the checks)."""
    try:
        fd = os.open(capture, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        raise ExcerptRefused("info", "there is no capture file, so no excerpt") from None
    except OSError as error:
        raise ExcerptRefused(
            "unknown", f"the capture could not be opened ({errno.errorcode.get(error.errno or 0)})"
        ) from None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ExcerptRefused("fail", "the capture is not a regular file")
        end = before.st_size
        start = max(0, end - MAX_COPY_BYTES)
        window = start - 1 if start else 0  # one byte back: was the cut exactly at a line boundary?
        try:
            first = _read_range(fd, window, end)
            if on_read is not None:
                on_read()
            second = _read_range(fd, window, end)
            after = os.fstat(fd)
            path_now = os.stat(capture)  # noqa: PTH116  (follows links, like the open above)
        except FileNotFoundError:
            raise ExcerptRefused("unknown", "the capture vanished while it was copied: run the doctor again") from None
        except OSError as error:
            raise ExcerptRefused(
                "unknown", f"the capture could not be read ({errno.errorcode.get(error.errno or 0)})"
            ) from None
    finally:
        os.close(fd)
    same_file = (path_now.st_dev, path_now.st_ino) == (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
    if not same_file or after.st_size < end or first != second:
        raise ExcerptRefused("unknown", "the capture changed while it was copied: run the doctor again")
    data = first
    if start:
        # Dropping the partial line the window opens in, unless the byte before it was a newline.
        data = data[1:] if data[:1] == b"\n" else data[data.find(b"\n") + 1 :] if b"\n" in data else b""
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return b"".join(line + b"\n" for line in lines[-MAX_COPY_LINES:])


def _write_new(dir_fd: int, name: str, data: bytes) -> None:
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=dir_fd,
    )
    sc._make_private(fd)  # noqa: SLF001 - the umask may have cut the mode the open asked for
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _open_copy(name: str, dir_fd: int) -> BinaryIO:
    """The copy opened by name in the held work directory, never through a link, and only if it is a regular file (a
    FIFO would otherwise block the open). A swapped directory name cannot lead this anywhere else."""
    fd = os.open(
        name,
        os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=dir_fd,
    )
    return os.fdopen(fd, "rb")


def _identity(info: os.stat_result) -> tuple[int, ...]:
    """What makes the copy this file as it was checked: device, inode, mode, size, modification time and status-change
    time (an in-place rewrite that restores the mtime still moves the ctime, and so does a swap and restore)."""
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _check_copy(name: str, dir_fd: int) -> tuple[int, ...]:
    """The scrubbed copy must still be one regular file of ours with mode 0600 (a scrub replaces it); looked at through
    the work directory's descriptor, as the file the descriptor's directory holds. Returns its identity, which the
    read must find again."""
    try:
        handle = _open_copy(name, dir_fd)
    except OSError:  # missing, a link (ELOOP) or anything else we cannot open
        raise ExcerptRefused("fail", "the copy is not a private regular file") from None
    with handle:
        info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and stat.S_IMODE(info.st_mode) != 0o600):
        raise ExcerptRefused("fail", "the copy is not a private regular file")
    return _identity(info)


def _read_copy(name: str, dir_fd: int, checked: tuple[int, ...]) -> list[bytes]:
    """The copy's lines, read only if the name still holds the file `_check_copy` saw (the name inside the held
    directory can change between the two opens)."""
    try:
        handle = _open_copy(name, dir_fd)
    except OSError:  # a link now (ELOOP), a directory, gone
        raise ExcerptRefused("fail", "the copy is not a private regular file") from None
    with handle:
        if _identity(os.fstat(handle.fileno())) != checked:
            raise ExcerptRefused("fail", "the copy is not the file that was checked, so no excerpt")
        data = handle.read(MAX_COPY_BYTES + 2 * READ_CHUNK)
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


# ---- rendering --------------------------------------------------------------------------------------------------


def _line_text(text: str) -> str:
    """One check line made safe for the file: ASCII only, no backtick (the fence), else withheld."""
    flat = " ".join(text.replace("`", "'").split())
    return flat if LINE_OK.fullmatch(flat) else "(line withheld: it held characters outside printable ASCII)"


def _drops(projection: ep.Projection) -> str:
    return (
        f"dropped whole, never shown: otel mirror records {projection.otel}; records of a kind this version does not "
        f"list {projection.unknown_kind}; lines that are not a JSON object {projection.unreadable}; "
        f"lines over {ep.MAX_LINE} bytes {projection.oversize}"
    )


def render(
    projection: ep.Projection,
    scrub_report: str,
    window_lines: int,
    checks: Sequence[tuple[str, str, str]],
    python_version: str,
    platform: str,
) -> str:
    kinds = ", ".join(f"{kind} {n}" for kind, n in sorted(projection.counts.items())) or "none"
    body = [
        (
            f"copy: the last {window_lines} lines of the capture (at most {MAX_COPY_LINES} lines or "
            f"{MAX_COPY_BYTES} bytes)"
        ),
        f"records by kind: {kinds}",
        _drops(projection),
        f"the last {len(projection.records)} records of a known kind, projected:",
    ]
    body += [
        json.dumps(record, ensure_ascii=True, allow_nan=False, separators=(",", ":")) for record in projection.records
    ]
    lines = [
        "# usage-observer doctor excerpt",
        "",
        "Read this file before you paste it anywhere.",
        "",
        "## Environment",
        "",
        f"- Python running the doctor: {python_version}",
        f"- Platform: {platform}",
        "",
        "## Scrub report",
        "",
        "```text",
        _line_text(scrub_report),
        "```",
        "",
        "## Checks",
        "",
        "```text",
        *(_line_text(f"[{level}] {label}: {text}") for label, level, text in checks),
        "```",
        "",
        "## Excerpt",
        "",
        "```text",
        *body,
        "```",
        "",
        "## Caveats",
        "",
        *(f"- {caveat}" for caveat in CAVEATS),
        "",
    ]
    text = "\n".join(lines)
    if not PRINTABLE.fullmatch(text):
        raise ExcerptRefused("fail", "the excerpt held a character outside printable ASCII")
    return text


def write_excerpt(dest: Path, text: str, *, parent_fd: int | None = None) -> None:
    """Write `text` to `dest` (0600) through a temporary file in the same directory, then link it into place: an
    existing `dest`, a link or a directory included, is never replaced. Every step goes through one descriptor for
    the directory (`parent_fd`, or `dest`'s directory opened once here), so a directory swapped for a link midway
    cannot send the temporary file and the link to different places."""
    own_fd = parent_fd is None
    if parent_fd is None:
        parent_fd = os.open(dest.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        _write_through(parent_fd, dest.name, text)
        with contextlib.suppress(OSError):
            os.fsync(parent_fd)
    finally:
        if own_fd:
            os.close(parent_fd)


def _write_through(parent_fd: int, name: str, text: str) -> None:
    tmp_name = f".doctor-excerpt-{secrets.token_hex(8)}"
    fd = os.open(
        tmp_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=parent_fd,
    )
    try:
        sc._make_private(fd)  # noqa: SLF001 - the umask may have cut the mode the open asked for
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
        except FileExistsError:
            raise ExcerptRefused("fail", "the output file exists: the doctor never overwrites a file") from None
        except OSError as error:
            if error.errno not in (errno.EPERM, errno.ENOTSUP, errno.EXDEV, errno.EMLINK, errno.ENOSYS):
                raise
            try:  # no hard links here: a check and a rename, which a race can beat
                os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            else:
                raise ExcerptRefused("fail", "the output file exists: the doctor never overwrites a file") from None
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name, dir_fd=parent_fd)


# ---- signals ----------------------------------------------------------------------------------------------------


def _terminate(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)  # the `finally` of build_excerpt removes the directories


@contextlib.contextmanager
def _exit_on_signals() -> Any:
    previous: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP"):
            number = getattr(signal, name, None)
            if number is not None:
                previous[number] = signal.signal(number, _terminate)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


# ---- the pipeline ------------------------------------------------------------------------------------------------


def _report_left(done: bool, out_dir: Path | None) -> None:
    """The work directory could not be removed: say so. Inside a refusal the reason grows; after a success the run
    becomes a refusal (and takes its own excerpt directory with it), because an unprojected copy may be left."""
    note = "the temporary work directory could not be removed (it was renamed away or is stuck)"
    pending = sys.exc_info()[1]
    if isinstance(pending, ExcerptRefused):
        pending.reason = f"{pending.reason}; {note}"
        pending.args = (pending.reason,)
    elif pending is None:
        if done:
            _remove_tree(out_dir)
        raise ExcerptRefused("fail", note)


@dataclass
class _Run:
    """What one `build_excerpt` call has made so far: the work directory (with its descriptor), the excerpt's own
    directory, and whether the excerpt was written."""

    work: Path | None = None
    work_fd: int | None = None
    out_dir: Path | None = None
    out_fd: int | None = None
    done: bool = False

    def guard(self) -> None:
        if self.work is None or self.work_fd is None or not same_dir(self.work, self.work_fd):
            raise ExcerptRefused("fail", "the work directory was replaced while the doctor ran, so no excerpt")


def _scrub_copy(run: _Run, copy: Path) -> Any:
    """Scrub the copy in place; the scrub's result, or a refusal."""
    try:
        (result,) = sc.scrub_files([copy], dir_fd=run.work_fd)
    except Exception as error:  # any scrub failure: no excerpt, the type name only
        raise ExcerptRefused("fail", f"the scrub of the copy failed ({type(error).__name__})") from None
    run.guard()
    if result.unscrubbed:
        raise ExcerptRefused("fail", f"the scrub left {result.unscrubbed} lines unscrubbed, so no excerpt")
    return result


PROC_FDS = Path("/proc/self/fd")


def _held_copy(work_fd: int, copy: Path) -> Path:
    """The path the content check reads the copy by. Where `/proc/self/fd` is a directory (Linux) that is the held work
    directory's own descriptor, which no swap of the work directory's name can redirect; elsewhere, or if the entry
    does not lead to the held directory, it is the copy's path, and the `run.guard()` after the check is the net."""
    through = PROC_FDS / str(work_fd)
    try:
        held, found = os.fstat(work_fd), through.stat()
    except OSError:
        return copy
    if (held.st_dev, held.st_ino) != (found.st_dev, found.st_ino):
        return copy
    return through / COPY_NAME


def _project_copy(work_fd: int, lines: int, checked: tuple[int, ...]) -> ep.Projection:
    try:
        return ep.project_lines(_read_copy(COPY_NAME, work_fd, checked), min(max(lines, 1), ep.MAX_KEEP))
    except ep.ProjectionRefused:  # the net: a key or a string outside the allowlist, so no excerpt at all
        raise ExcerptRefused("fail", "the projection's own check refused a record, so no excerpt") from None


def _destination(run: _Run, home: Path, out: Path | None) -> Path:
    if out is None:
        run.out_dir = make_private_dir(home, OUT_PREFIX)
        run.out_fd = open_work_dir(run.out_dir)
        return run.out_dir / EXCERPT_NAME
    return Path(os.path.abspath(out))  # noqa: PTH100 - abspath, unlike resolve, does not follow a link


def _clean_up(run: _Run, keep: bool) -> None:
    """The `finally` of `build_excerpt`: remove what the run made (a kept work directory stays after a success)."""
    if not run.done:
        if run.out_fd is not None and run.out_dir is not None:
            _remove_work(run.out_dir, run.out_fd)  # through the descriptor: a swapped name is never followed
        else:
            _remove_tree(run.out_dir)
    left = False
    if run.work_fd is not None and run.work is not None:
        if not (run.done and keep):
            left = not _remove_work(run.work, run.work_fd)
        os.close(run.work_fd)
    elif not (run.done and keep):
        left = not _remove_tree(run.work)
    if run.out_fd is not None:
        os.close(run.out_fd)
    if left:
        _report_left(run.done, run.out_dir)


def build_excerpt(
    capture: Path,
    home: Path,
    *,
    content_check: Callable[[Path], Any],
    lines: int = DEFAULT_LINES,
    out: Path | None = None,
    keep: bool = False,
    checks: Sequence[tuple[str, str, str]] = (),
    on_read: Callable[[], None] | None = None,
) -> Built:
    """Build the excerpt or raise `ExcerptRefused`. `content_check(copy)` returns an object with `.level` and
    `.text` (`doctor_checks.check_content`); `checks` are (label, level, text) lines for the file."""
    if out is not None and not Path(os.path.abspath(out)).parent.is_dir():  # noqa: PTH100 - abspath, unlike resolve, does not follow a link
        raise ExcerptRefused("fail", "the directory of the output file does not exist")
    sweep_stale()
    run = _Run()
    with _exit_on_signals():
        try:
            run.work = make_private_dir(home, WORK_PREFIX)
            work_fd = run.work_fd = open_work_dir(run.work)
            copy = run.work / COPY_NAME
            data = read_tail(capture, on_read)
            copied = data.count(b"\n")
            if copied == 0:
                raise ExcerptRefused("info", "the capture's tail holds no complete line, so no excerpt")
            _write_new(run.work_fd, COPY_NAME, data)
            run.guard()
            result = _scrub_copy(run, copy)
            checked = _check_copy(COPY_NAME, work_fd)
            verdict = content_check(_held_copy(work_fd, copy))
            run.guard()
            if verdict.level != "ok":
                raise ExcerptRefused(
                    "fail", f"the content check of the scrubbed copy was not clean ({verdict.level}), so no excerpt"
                )
            projection = _project_copy(work_fd, lines, checked)
            run.guard()  # the name must still lead to the directory we read (it is shown to the user with --keep)
            text = render(
                projection,
                sc.describe(COPY_NAME, result),
                copied,
                checks,
                ".".join(map(str, sys.version_info[:3])),
                sys.platform,
            )
            dest = _destination(run, home, out)
            if run.out_fd is None:
                write_excerpt(dest, text)
            else:
                write_excerpt(dest, text, parent_fd=run.out_fd)  # into the directory we made, whatever its name now is
                if not same_dir(dest.parent, run.out_fd):  # the name no longer leads there: do not point the user at it
                    raise ExcerptRefused(
                        "fail", "the output directory was replaced while the doctor ran, so no excerpt"
                    )
            run.done = True
            note = (
                f"{copied} lines copied, {result.blanked} blanked by the scrub; dropped whole: otel {projection.otel}, "
                f"unknown kind {projection.unknown_kind}, not objects {projection.unreadable}, "
                f"oversize {projection.oversize}"
            )
            return Built(dest, text, run.work if keep else None, note)
        finally:
            _clean_up(run, keep)
