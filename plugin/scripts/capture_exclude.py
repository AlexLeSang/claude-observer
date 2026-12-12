"""Keep the usage-observer capture out of the user's git.

The plugin writes `logs/agent-telemetry.mod.jsonl` into the user's own project. Without this, `git add -A`
commits models, costs, tool names, file paths and session ids. After each append, `ensure_excluded` asks git
whether the capture, its rotations and its sidecars are ignored; when one is not, it adds anchored lines to the
repository's `info/exclude`: local, never committed, no tracked file touched.

- `git rev-parse --git-path info/exclude` names the file, so a linked worktree writes the COMMON git dir's
  copy and a `.git` that is a pointer file (worktree, submodule) works as git resolves it.
- The capture's directory is resolved through symlinks first: a capture that really lives outside the work
  tree (an absolute `capture` option, a symlinked `logs/`) is skipped, and so is a project that is not a git
  repo (or a bare one).
- Every line is anchored with a leading `/` and every glob character, space and backslash in the path is
  backslash-escaped, so a hostile directory name cannot widen the pattern. A path with a newline or other
  control byte is not written at all (it would inject lines): a warning instead.
- The lines also cover the leftovers of scrub_capture.py and split_capture.py (`.scrub-<token>`, `.scrub-late-<token>`,
  `.splitting`, and the `.<N>` forms): they hold the capture's own records. A block the previous release wrote holds
  broad `.scrub-*` lines that also hid notes: it gets a negation of each (exact line), then the narrowed lines.
- `info/exclude` as a symlink is followed only when the real target (every link and `..` resolved) is a regular
  file or a missing name inside `<git dir>/info/` (a dotfile manager keeping the file next to it): a link to
  git's `config`, a hook, a tracked `.gitignore` or anything outside `.git` is a warning instead. The target is
  opened O_NOFOLLOW and checked again after the open, so a swap in between is refused too. The file is created
  relative to its directory's descriptor, and that directory is reached by walking its real path component by
  component, each opened O_NOFOLLOW: a component swapped for a link after the path was resolved is refused and
  creates nothing outside `.git/info`. A link swapped in before the resolving cannot be told from one the user keeps
  (git follows it too), so it is followed.
  A symlinked `info` directory is refused too.
- Everything runs under one deadline, ENSURE_BUDGET_SECONDS (1 s) at most, after the batch is written. Every
  flush passes a deadline (`--exclude-budget`) that can cut it shorter, so the helper cannot outlast the plugin's
  append timeout.
- Never raises. The result is a warning string for a case the user should know about (read-only `.git`, a
  tracked capture (checked at every call), a pattern a `.gitignore` negation overrides), else None. The
  appender prints it on stderr and the plugin shows it once.
"""

from __future__ import annotations

import contextlib
import errno
import math
import os
import re
import stat
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

try:
    import fcntl

    _HAS_FLOCK = True
except ImportError:  # pragma: no cover - Windows
    _HAS_FLOCK = False

from capture_paths import _GIT_ENV_DROPPED

WARNING_PREFIX = "git-exclude:"
GIT_TIMEOUT_SECONDS = 3
# One deadline for everything `ensure_excluded` does (git calls and the lock wait). The appender runs it after the
# batch is written, under the plugin's 10 s append timeout (shorter on the final flush): a timeout there makes the
# plugin requeue and rewrite a batch that is already on disk, so this stays far below it.
ENSURE_BUDGET_SECONDS = 1.0
# The ceiling of the appender's `--rollup-budget` and `--exclude-budget` flags: seconds from the appender's start, far
# above any append timeout the plugin passes. The exclude step itself still takes at most ENSURE_BUDGET_SECONDS.
MAX_DEADLINE_SECONDS = 60.0
# What the appender and the rotation write next to the capture (agent_telemetry.py): `.N` rotations, the flock
# sidecar, the rotation claim and its breaker guard.
SIDECAR_SUFFIXES = (b".lock", b".rotating", b".rotating.breaking")
# The rollup ledger and its open sidecar (rollup_ledger.py): fixed names in the capture's directory.
LEDGER_FILES = (b"agent-telemetry.rollup.jsonl", b"agent-telemetry.rollup.open.jsonl")
# What the ledger writer puts next to each of them: its flock file, the temp file of an atomic rewrite and the spool
# (batches a busy lock kept from being folded).
LEDGER_SIDECARS = (b".lock", b".writing", b".spool")
# The temp file of one atomic rewrite, `<name>.writing-<8 hex digits>` (one per writer), left behind by a crashed one.
LEDGER_TEMP_TOKEN = b"[0-9a-f]" * 8
# What an interrupted or failed run of scrub_capture.py (`<name>.scrub-<token>` temp, `<name>.scrub-late-<token>` saved
# tail) and split_capture.py (`<name>.splitting`) leaves: the capture's own records, so `git add -A` must not take them.
# The token is 8 characters of `[a-z0-9_]` (`tempfile.mkstemp`, or 4 random bytes in hex), no dot: so a note such as
# `<name>.scrub-notes.md` is not hidden. The rotated file's version is `<name>.<N>.<suffix>`. Each ends in a fixed
# word or token, so `.[0-9]*` there hides no user note.
_TOKEN = b"[a-z0-9_]" * 8
LEFTOVER_PATTERNS = (
    b".splitting",
    b".[0-9]*.splitting",
    b".scrub-" + _TOKEN,
    b".scrub-late-" + _TOKEN,
    b".[0-9]*.scrub-" + _TOKEN,
    b".[0-9]*.scrub-late-" + _TOKEN,
)
# Rotation names are `<capture>.<N>`, N a plain number (agent_telemetry.rotated_captures); gitignore cannot say "digits
# only" for any length, so one pattern per length up to 4 digits. `.[0-9]*` would also hide `<capture>.1notes.md`.
ROTATION_PATTERNS = tuple(b"." + b"[0-9]" * n for n in range(1, 5))
# What `git check-ignore` is asked about: one representative of each pattern.
PROBE_SUFFIXES = (
    b"",
    b".1",
    *SIDECAR_SUFFIXES,
    b".splitting",
    b".1.splitting",
    b".scrub-q1w2e3r4",
    b".scrub-late-ab_12xyz",
    b".1.scrub-q1w2e3r4",
    b".1.scrub-late-ab_12xyz",
)
# The previous release stored these two broad lines (`.scrub-*` also hides `<name>.scrub-notes.md`). Lines are only ever
# appended, so an exclude that holds one gets a negation of it, then the narrowed lines again (the last match wins).
_WIDE_SCRUB = (b".scrub-*", b".[0-9]*.scrub-*")
# A name the narrowed lines leave visible. Hidden next to an otherwise complete block: a stored broad line may be the cause.
NOTE_PROBE = b".scrub-notes.md"
_COMMENT = b"# usage-observer plugin: local capture, never commit (added automatically)"
_READ_CAP = 1 << 24
_GLOB_CHARS = frozenset(b"\\*?[] ")


def _run(
    cwd: Path, args: list[str], deadline: float, stdin: bytes | None = None
) -> tuple[subprocess.CompletedProcess[bytes] | None, bool]:
    """`git <args>` in `cwd` without the variables that redirect git, and whether git ran out of time: (None, True)
    when the `deadline` (time.monotonic) had passed or git hung past it, (None, False) when git is missing or
    could not start."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None, True
    env = {key: value for key, value in os.environ.items() if key not in _GIT_ENV_DROPPED}
    # The repository's own config is untrusted (a clone the user did not write): `core.fsmonitor` makes
    # `git ls-files` run the program it names (measured, git 2.x), so it is switched off for every call. The
    # user's global and system config stay: `safe.directory` lives there and nothing in them is repository-
    # controlled. No optional lock: these are read-only questions.
    env["GIT_OPTIONAL_LOCKS"] = "0"
    # English messages: `refused` below reads one of git's own (a locale would translate it).
    env["LC_ALL"] = "C"
    try:
        ran = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", *args],
            cwd=cwd,
            env=env,
            input=stdin,
            capture_output=True,
            timeout=min(GIT_TIMEOUT_SECONDS, left),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, True
    except (OSError, subprocess.SubprocessError):
        return None, False
    return ran, False


def git(
    cwd: Path, args: list[str], deadline: float, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes] | None:
    """`git <args>` in `cwd` without the variables that redirect git; None when git is missing, hangs, or the
    `deadline` (time.monotonic) has passed."""
    return _run(cwd, args, deadline, stdin)[0]


def refused(ran: subprocess.CompletedProcess[bytes] | None) -> bool:
    """Whether git answered "dubious ownership": it refuses a repository another user owns (exit 128, the same
    exit as "not a repository"), so it says nothing about what the repository tracks. `_run` fixes the language."""
    return ran is not None and ran.returncode == 128 and b"dubious ownership" in ran.stderr


_ASCII_SWAP = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)


def _swap_ascii_case(name: str) -> str:
    """`name` with each ASCII letter in the other case. `str.swapcase` is not used: it turns a dotless i (U+0131) into `I`
    and the sharp s (U+00DF) into `SS`, names no file system folds to."""
    return name.translate(_ASCII_SWAP)


def _directory_ignores_case(here: Path) -> bool:
    """Whether the file system holding `here` opens a name in another letter case: the nearest existing component
    of `here` with an ASCII letter (the file itself, else the directory holding it, and so on up: a tracked file
    deleted from the work tree, or a name of digits, still says) is probed under its swapped-case name. Present
    and the same file: case-blind. Absent, or another file: it tells the cases apart. Nothing to probe, or the
    probe failing, is True: the case-blind match is the safe side."""
    answer = _probe_case(here)
    if answer is not None:
        return answer
    # The directory holding `here` decides its lookups (case folding can be per directory: ext4/tmpfs +F, a
    # mount point): ask another entry there, never a directory higher up.
    try:
        with os.scandir(here.parent) as entries:
            for entry in entries:
                answer = _probe_case(here.parent / entry.name)
                if answer is not None:
                    return answer
    except OSError:
        pass  # the directory cannot be listed: no sibling to ask, so the default below stands
    return True


def _probe_case(part: Path) -> bool | None:
    swapped = _swap_ascii_case(part.name)
    if swapped == part.name or not os.path.lexists(part):
        return None
    other = part.with_name(swapped)
    try:
        before = part.stat()
        if not os.path.lexists(other):
            return False
        return os.path.samestat(before, other.stat()) or not os.path.samestat(before, part.stat())
    except OSError:
        return True


# A candidate glob must never miss a name the file system treats as the same file. A case-folding file system
# (ext4/tmpfs casefold, APFS) compares names through NFD and case folding, git's `icase` folds ASCII letters only.
# Closed grammar of what is wildcarded (each alternative is a `*` in the glob), tried in this order at each position:
#   1. an ASCII string some non-ASCII character folds to: `ff`, `ffi`, `ffl`, `fi`, `fl`, `ss`, `st`, `k`, `s`, `;`,
#      a backtick (U+00DF, U+017F, U+037E, U+1E9E, U+1FEF, U+212A, U+FB00 to U+FB06). These come first: `re` takes the
#      first alternative that matches, not the longest, and an ASCII string must be consumed whole;
#   2. an ASCII character (not `/`) followed by a non-ASCII one: NFC `ä` is `a` + U+0308 in NFD, and 494 code points
#      fold to an ASCII letter plus combining marks;
#   3. any character (not `/`) after a non-ASCII one: it can be the other half of a fold that crosses the boundary
#      (U+0149 folds to U+02BC `n`; asked `ßt` against the index `sﬆ`, where the `t` is half of U+FB06);
#   4. any non-ASCII character.
# A match is tried at every position (`_wildcard_mask`), so overlapping spellings all count.
# The glob is only a candidate list: the names it lists are filtered by `_lists` (what the file system compares).
# Over-wide is safe, too narrow is a false "untracked". The tests derive the whole closed list from `unicodedata`
# and brute-force every spelling pair over a small alphabet.
# Only the ASCII alternatives ignore case, and only ASCII case (`(?ai:`): a global IGNORECASE makes `[^\x00-\x7f]`
# skip U+0130 and U+212A, which Python's case folding equates with ASCII letters.
_FOLD_CHUNK = re.compile(r"(?ai:ff|f[il]|s[st]|[ks;`])|[^/](?=[^\x00-\x7f])|(?<=[^\x00-\x7f])[^/]|[^\x00-\x7f]")
_GLOB_SPECIAL = re.compile(r"[\\*?\[\]]")


def _tracked_pathspec(top: Path, rel: str, deadline: float) -> str:
    """The pathspec asking whether `rel` is in the index. It matches in any letter case, because a repository
    cloned on a case-insensitive file system lists `Alert-Calibration.json` for the file the user sees as
    `alert-calibration.json`; but only when the repository says it ignores case (`core.ignorecase`): on a
    case-sensitive one a differently cased name is another file. Git reads an unset `core.ignorecase` (exit 1,
    what `git init` leaves on a case-sensitive file system) as `false`, so does this, unless the directory itself
    ignores case (a linked worktree or a copied checkout on a case-blind file system keeps the setting unset):
    then the other letter case opens the same file. Anything else (git failing,
    out of time) keeps the case-blind match: the safe side. Git's `icase` folds ASCII letters only, so a name with
    anything `_FOLD_CHUNK` lists (the closed grammar above it) is asked as a glob in which each such run is a `*` (the
    rest escaped to stay literal). That glob is a candidate list only: `_lists` keeps the names the file system
    would call the same."""
    ran, _ = _run(top, ["config", "--type=bool", "core.ignorecase"], deadline)
    says_false = ran is not None and (ran.returncode == 1 or (ran.returncode == 0 and ran.stdout.strip() == b"false"))
    # The repository's word is not the file system's: a linked worktree or a copied checkout on a case-blind
    # directory keeps `core.ignorecase` unset. Ask the directory itself.
    if says_false and not _directory_ignores_case(top / rel):
        return ":(literal)" + rel
    wild = _wildcard_mask(rel)
    if not any(wild):
        return ":(literal,icase)" + rel
    parts: list[str] = []
    for char, is_wild in zip(rel, wild, strict=True):
        if not is_wild:
            parts.append(_GLOB_SPECIAL.sub(r"\\\g<0>", char))
        elif not parts or parts[-1] != "*":
            parts.append("*")
    return ":(glob,icase)" + "".join(parts)


def _nfdicf(name: str) -> str:
    """The name as a case-folding file system compares it: NFD, case folded, NFD again.

    Known gap, accepted: Python's Unicode tables (16) are newer than the kernel's casefold table (12.1). A code point
    added after 12.1 that folds to another one makes two names equal here that the kernel keeps apart. The only
    effect is a false "tracked" (a warning, never a missed one), so it fails closed."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _lists(spec: str, rel: str, stdout: bytes) -> bool:
    """Whether the `git ls-files -z` output of `spec` names `rel`. A literal pathspec is exact (git's own match): any
    output counts. A glob is only a candidate list, wider than the name: some listed name must equal `rel` as the
    file system compares it (`_nfdicf`)."""
    if not stdout:
        return False
    if not spec.startswith(":(glob"):
        return True
    want = _nfdicf(rel)
    return any(_nfdicf(os.fsdecode(name)) == want for name in stdout.split(b"\0"))


def _wildcard_mask(rel: str) -> list[bool]:
    """Per character: whether some non-ASCII spelling git's `icase` cannot fold could stand for it. A match is
    tried at every position, so overlapping spellings (`s` then `st`) all count."""
    mask = [False] * len(rel)
    for start in range(len(rel)):
        hit = _FOLD_CHUNK.match(rel, start)
        if hit:
            mask[start : hit.end()] = [True] * (hit.end() - start)
    return mask


def _out(ran: subprocess.CompletedProcess[bytes] | None) -> bytes | None:
    if ran is None or ran.returncode != 0:
        return None
    return ran.stdout.removesuffix(b"\n") or None


def escape_pattern(raw: bytes) -> bytes:
    """`raw` as a literal gitignore pattern: each of backslash, `*`, `?`, `[`, `]` and space gets a backslash.
    (`#` and `!` only matter at the start, and every pattern here starts with `/`.)"""
    return b"".join(b"\\" + bytes([b]) if b in _GLOB_CHARS else bytes([b]) for b in raw)


def ledger_rels(rel: bytes) -> list[bytes]:
    """The rollup ledger's files for the capture at `rel`: fixed names in the capture's directory, each with its
    sidecars."""
    head = rel[: rel.rfind(b"/") + 1]
    return [head + name + suffix for name in LEDGER_FILES for suffix in (b"", *LEDGER_SIDECARS)]


def ledger_temp_stems(rel: bytes) -> list[bytes]:
    """What the temp file of an atomic rewrite of each ledger file for the capture at `rel` starts with."""
    head = rel[: rel.rfind(b"/") + 1]
    return [head + name + b".writing-" for name in LEDGER_FILES]


def patterns(rel: bytes, *, sidecars: bool = True) -> list[bytes]:
    """The exclude lines for the capture at `rel` (relative to the work tree, `/`-separated bytes); with
    `sidecars` False just the file itself (a report output has no rotations, lock files or ledger)."""
    base = b"/" + escape_pattern(rel)
    if not sidecars:
        return [base]
    return [
        base,
        *(base + rotation for rotation in ROTATION_PATTERNS),
        *(base + suffix for suffix in SIDECAR_SUFFIXES),
        *(base + leftover for leftover in LEFTOVER_PATTERNS),
        *(b"/" + escape_pattern(ledger) for ledger in ledger_rels(rel)),
        *(b"/" + escape_pattern(stem) + LEDGER_TEMP_TOKEN for stem in ledger_temp_stems(rel)),  # the token is a glob
    ]


def probes(rel: bytes, *, sidecars: bool = True) -> list[bytes]:
    """What `git check-ignore` is asked about for the capture at `rel`: one name for each line of `patterns`."""
    if not sidecars:
        return [rel]
    return [
        *(rel + suffix for suffix in PROBE_SUFFIXES),
        *ledger_rels(rel),
        *(stem + b"0a1b2c3d" for stem in ledger_temp_stems(rel)),
    ]


_PLAIN_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[+-]?inf(?:inity)?", re.IGNORECASE)


def parse_budget(raw: str, ceiling: float = ENSURE_BUDGET_SECONDS) -> float:
    """A budget flag's text as seconds in [0, `ceiling`]. Anything that is not a plain number (empty, `nan`, a
    non-ASCII digit, an underscore, a space, hex) is 0: no work at all is the safe answer for a junk value; `inf` and
    large values are the ceiling, negative ones 0."""
    if not _PLAIN_NUMBER.fullmatch(raw):
        return 0.0
    return _clamp(float(raw), ceiling)


def _clamp(value: float, ceiling: float = ENSURE_BUDGET_SECONDS) -> float:
    if value != value:  # NaN  # noqa: PLR0124  # NaN is the one value not equal to itself
        return 0.0
    return min(max(value, 0.0), ceiling)


def _unsafe(rel: bytes) -> bool:
    """A control byte (newline, CR, NUL, tab, escape...) cannot be written to an exclude line safely."""
    return any(b < 0x20 or b == 0x7F for b in rel)


@contextlib.contextmanager
def _locked(fd: int, deadline: float) -> Iterator[None]:
    """An exclusive flock on the exclude file, so two appenders do not interleave; unlocked where flock itself
    fails. A holder that outlasts the `deadline` raises TimeoutError (an OSError): a stuck lock cannot stall the
    appender."""
    held = False
    if _HAS_FLOCK:
        while not held:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except BlockingIOError:  # noqa: PERF203 - a short poll loop; the exception is the signal
                if time.monotonic() >= deadline:
                    raise TimeoutError(errno.EAGAIN, "exclude file is locked") from None
                time.sleep(0.01)
            except OSError:
                break
    try:
        yield
    finally:
        if held:
            fcntl.flock(fd, fcntl.LOCK_UN)


def _real(path: Path | str) -> Path:
    return Path(os.path.realpath(path))


def _target(exclude: Path) -> Path:
    """`exclude`, or, when it is a symlink, the file it really names: only if that stays inside `<git dir>/info/`
    (links, chains and `..` resolved by realpath). Anything else (git's config, a hook, a tracked .gitignore, a
    file outside .git, a directory, a loop) raises OSError: the caller warns."""
    if not exclude.is_symlink():
        return exclude
    root = _real(exclude.parent.parent) / "info"
    target = _real(exclude)
    if root not in target.parents:
        raise OSError(errno.ELOOP, "exclude is a symlink that leaves .git/info")
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise OSError(errno.ELOOP, "exclude link does not end at a regular file")
    return target


def _open_in_checked_directory(exclude: Path, target: Path) -> int:
    """Open (creating) `target` for appending, relative to its directory's descriptor, creating the directory too.
    The directory is resolved through links once (`target` itself when `_target` followed a link: already real; else the
    directory above `info`, and `info` stays a name that must not be a link), then
    walked from the root one component at a time, each opened O_NOFOLLOW relative to its parent's descriptor (a missing
    one made the same way). A component swapped for a link after the resolving is ELOOP, and nothing is created
    through it; a link swapped in before it is, to this code, a link the user keeps (git follows it too). The file name
    is opened O_NOFOLLOW as well."""
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_DIRECTORY"):  # pragma: no cover - Windows
        target.parent.mkdir(parents=True, exist_ok=True)
        return os.open(target, flags, 0o644)
    # A followed link is already real. Otherwise the git dir is resolved but `info` itself is not: a link there is refused.
    directory = target.parent if target != exclude else _real(target.parent.parent) / target.parent.name
    dir_fd = _walk_directory(directory)
    try:
        return os.open(target.name, flags, 0o644, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def _walk_directory(directory: Path) -> int:
    """A descriptor for the real `directory` (absolute, no link in it), made component by component without following
    a link; a missing component is created. ELOOP or ENOTDIR (OSError) when one is a link or not a directory."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(directory.anchor, flags)
    try:
        for name in directory.parts[1:]:
            try:
                nxt = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o777, dir_fd=fd)
                nxt = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def _lines_of(data: bytes) -> set[bytes]:
    return {line.removesuffix(b"\r") for line in data.split(b"\n")}


def _scrub_upgrade(lines: list[bytes], have: set[bytes]) -> list[bytes]:
    """For an exclude that holds the previous release's exact broad `.scrub-*` line of `lines[0]` (the capture's own
    line) and no negation of it yet: the negation(s), then the narrowed scrub lines of `lines`; else nothing. Another
    capture's line, or a rule of the user's own, is not it: the match is on the whole line."""
    if not lines:
        return []
    base = lines[0]
    negations = [b"!" + base + wide for wide in _WIDE_SCRUB if base + wide in have and b"!" + base + wide not in have]
    if not negations:
        return []
    return [*negations, *(line for line in lines[1:] if b".scrub-" in line[len(base) :])]


def _read_exclude(path: Path) -> bytes:
    """The first `_READ_CAP` bytes of the exclude file for a read-only look (a link is followed: only reading); empty
    when it cannot be read (a directory, a missing file). Opened non-blocking, so a FIFO cannot hold it."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return b""
    try:
        return os.read(fd, _READ_CAP)
    except OSError:
        return b""
    finally:
        os.close(fd)


def has_stored_wide_scrub(exclude: Path, rel: bytes) -> bool:
    """Whether the exclude file holds the previous release's broad `.scrub-*` line for `rel` and no negation of it."""
    base = b"/" + escape_pattern(rel)
    return bool(_scrub_upgrade([base], _lines_of(_read_exclude(exclude))))


def _add_lines(exclude: Path, lines: list[bytes], deadline: float) -> None:
    """Append the lines of `lines` the file lacks (exact match, CR ignored), in one write, after a newline when
    the file does not end in one. Creates the file and its directory. A symlink at `exclude` is followed only
    inside `<git dir>/info/` (see `_target`); the final name is opened O_NOFOLLOW, so a link swapped in after
    the check is an ELOOP error, and the opened file is compared with the resolved name again. The directory is
    walked without following links (`_walk_directory`)."""
    target = _target(exclude)
    fd = _open_in_checked_directory(exclude, target)
    try:
        if target != exclude:  # a followed link: the name must still lead to the file that was opened
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, _target(exclude).stat()):
                raise OSError(errno.ELOOP, "exclude link changed while it was opened")
        with _locked(fd, deadline):
            existing = b""
            if os.fstat(fd).st_size:
                os.lseek(fd, 0, os.SEEK_SET)
                chunks = []
                while chunk := os.read(fd, 1 << 20):
                    chunks.append(chunk)
                existing = b"".join(chunks)
            have = _lines_of(existing)
            upgrade = _scrub_upgrade(lines, have)
            missing = [line for line in lines if line not in have and line not in upgrade]
            missing += upgrade
            if not missing:
                return
            block = b"" if _COMMENT in have else _COMMENT + b"\n"
            prefix = b"\n" if existing and not existing.endswith(b"\n") else b""
            os.write(fd, prefix + block + b"\n".join(missing) + b"\n")
    finally:
        os.close(fd)


def unignored(top: Path, rels: list[bytes], deadline: float) -> list[bytes] | None:
    """The probes `git check-ignore` does not ignore. `--no-index`: a tracked file is judged by the patterns
    alone. None when git could not answer (missing, hung, past the deadline): the caller then stays silent."""
    ran = git(top, ["check-ignore", "--no-index", "-z", "--stdin"], deadline, b"\0".join(rels) + b"\0")
    if ran is None or ran.returncode not in (0, 1):
        return None
    ignored = {item for item in ran.stdout.split(b"\0") if item}
    return [rel for rel in rels if rel not in ignored]


def ensure_excluded(
    capture: Path, *, sidecars: bool = True, budget: float = ENSURE_BUDGET_SECONDS, what: str = "capture"
) -> str | None:
    """Make git ignore `capture` and its sidecars (just the file when `sidecars` is False, for the digest
    report's output); the warning for a case the user should know, else None. `what` is the noun
    the warnings use for the file ("capture", or "digest" for the report output).
    Takes at most about `budget` seconds (clamped to [0, ENSURE_BUDGET_SECONDS]; 0 does nothing)."""
    try:
        return _ensure(capture, time.monotonic() + _clamp(budget), sidecars=sidecars, what=what)
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError) as error:
        return f"{WARNING_PREFIX} could not keep the {what} out of git ({type(error).__name__})"


def tracked_warning(top: Path, rel: bytes, deadline: float, what: str) -> str | None:
    """Warn when git already tracks the capture: ignore rules do not stop a tracked file being committed. Runs at
    every call, ignored or not (one `git ls-files`, inside the deadline); the plugin shows the warning once."""
    # The case question gets at most half of what is left, so a hung `git config` cannot eat the listing's time.
    spec = _tracked_pathspec(top, os.fsdecode(rel), time.monotonic() + (deadline - time.monotonic()) / 2)
    tracked = git(top, ["ls-files", "-z", "--", spec], deadline)
    if tracked is not None and tracked.returncode == 0 and _lists(spec, os.fsdecode(rel), tracked.stdout):
        return f"{WARNING_PREFIX} the {what} is already tracked by git: run `git rm --cached` on it"
    return None


def tracked_state(path: Path, budget: float = GIT_TIMEOUT_SECONDS) -> str:
    """What git says of `path`, failing closed: "no" (outside a work tree, not listed, no git, a directory that is
    gone, a plain refusal that is not about ownership), "tracked" (listed in the index), "refused" (git refuses the
    repository as owned by another user: `refused`) or "timeout" (a call ran out of time: git did not say). Each
    of the two git calls gets `budget` seconds. The same question and the same safeguards (`_run`: no
    `core.fsmonitor`, no redirecting variables) as `tracked_warning`."""
    seconds = 0.0 if math.isnan(budget) else budget  # NaN is no time at all
    try:
        parent = path.parent.resolve()
        top_ran, timed_out = _run(parent, ["rev-parse", "--show-toplevel"], time.monotonic() + max(seconds, 0.0))
        if timed_out:
            return "timeout"
        if refused(top_ran):
            return "refused"
        top_out = _out(top_ran)
        if top_out is None or path.name in ("", ".", ".."):
            return "no"
        top = Path(os.fsdecode(top_out)).resolve()
        rel = os.fsdecode(os.fsencode((parent / path.name).relative_to(top).as_posix()))
        spec = _tracked_pathspec(top, rel, time.monotonic() + max(seconds, 0.0))
        ran, timed_out = _run(top, ["ls-files", "-z", "--", spec], time.monotonic() + max(seconds, 0.0))
    except (OSError, ValueError, UnicodeError):
        return "no"
    if timed_out or refused(ran):
        return "timeout" if timed_out else "refused"
    return "tracked" if ran is not None and ran.returncode == 0 and _lists(spec, rel, ran.stdout) else "no"


def is_tracked(path: Path, budget: float = GIT_TIMEOUT_SECONDS) -> bool:
    """Whether `path` may be tracked by git: a file a cloned repository ships. It fails closed: anything but a plain
    "no" from `tracked_state` (a timeout, a repository git refuses as owned by another user) is True, so the doctor
    warns and `--write` refuses a file that may be tracked."""
    return tracked_state(path, budget) != "no"


def _locate(capture: Path, deadline: float) -> tuple[Path, bytes] | None:
    """The work tree's top and the capture's path under it (`/`-separated bytes); None when there is nothing to
    exclude: no such directory, not a git repo, a bare one, git missing, the capture outside the work tree, or a
    name that is no file name."""
    parent = capture.parent.resolve()  # through symlinks: git sees where the file really is
    top_out = _out(git(parent, ["rev-parse", "--show-toplevel"], deadline))
    if top_out is None:
        return None
    top = Path(os.fsdecode(top_out)).resolve()
    try:
        rel_path = (parent / capture.name).relative_to(top)
    except ValueError:
        return None
    if capture.name in ("", ".", ".."):
        return None
    return top, os.fsencode(rel_path.as_posix())


def _exclude_file(top: Path, deadline: float) -> Path | None:
    """The repository's `info/exclude` as git resolves it; None when git cannot say."""
    where = _out(git(top, ["rev-parse", "--git-path", "info/exclude"], deadline))
    if where is None:
        return None
    return Path(os.path.abspath(top / os.fsdecode(where)))  # noqa: PTH100 - `git-path` is relative to cwd


def _blocks_git(exclude: Path) -> bool:
    """Whether `exclude` (a link is followed, as git does) is a FIFO, socket or device: a file git would block on
    or choke on. Looked at with `stat`, which never opens it. Missing, a directory or unreadable is not this case."""
    try:
        mode = os.stat(exclude).st_mode  # noqa: PTH116 - a plain stat of the name git itself opens
    except OSError:
        return False
    return not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))


def _write_and_verify(
    exclude: Path, top: Path, rel: bytes, probes: list[bytes], deadline: float, *, sidecars: bool, what: str
) -> str | None:
    """Add the exclude lines and ask git again: the warning for a write that failed or a rule that re-includes the
    file, else None (also when git could not answer)."""
    try:
        _add_lines(exclude, patterns(rel, sidecars=sidecars), deadline)
    except OSError as error:
        code = errno.errorcode.get(error.errno or 0, "error")
        return f"{WARNING_PREFIX} cannot write .git/info/exclude ({code}): the {what} may be committed by `git add`"
    if unignored(top, probes, deadline):  # None (git could not answer) stays silent
        return f"{WARNING_PREFIX} a .gitignore rule re-includes the {what}: it may be committed by `git add`"
    return None


def _ensure(capture: Path, deadline: float, *, sidecars: bool = True, what: str = "capture") -> str | None:
    located = _locate(capture, deadline)
    if located is None:
        return None
    top, rel = located
    if _unsafe(rel):
        return f"{WARNING_PREFIX} the {what} path has a control character, so it is not added to .git/info/exclude"
    # Looked at without asking git (a lookup costs a process per append): the usual layout, `.git` a directory in
    # the work tree. A `.git` pointer file (linked worktree, submodule) is not checked here.
    if _blocks_git(top / ".git" / "info" / "exclude"):
        # Every git call below reads the file: git would wait on it for the whole budget and say nothing.
        return f"{WARNING_PREFIX} .git/info/exclude is not a regular file, so the {what} is not added to it: remove it, or git may hang"
    names = probes(rel, sidecars=sidecars)
    asked = [*names, rel + NOTE_PROBE] if sidecars else names
    left = unignored(top, asked, deadline)
    if left is not None and sidecars:
        note_hidden = rel + NOTE_PROBE not in left
        left = [probe for probe in left if probe != rel + NOTE_PROBE]
    else:
        note_hidden = False
    exclude = _exclude_file(top, deadline) if left or note_hidden else None
    if left is None or (not left and not (exclude and has_stored_wide_scrub(exclude, rel))):
        # all ignored already, or git could not answer (tracked fails alike)
        return tracked_warning(top, rel, deadline, what)
    if exclude is None:
        return None
    warning = _write_and_verify(exclude, top, rel, names, deadline, sidecars=sidecars, what=what)
    return warning or tracked_warning(top, rel, deadline, what)
