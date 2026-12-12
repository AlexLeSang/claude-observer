"""One cleaning rule for a skill or agent-type name read from a capture.

A name is written by whoever authored the skill or agent file, and an old capture holds it as written. Every
report that prints one and every runner that hands a report to the model reads it through `clean_name`, so a
name can neither move the cursor (escape sequences, carriage return), start a line of its own (newline,
Unicode line and paragraph separators), reorder the text next to it (bidi controls) nor take a row's width.
The plugin applies the same rule when it records a name (`cleanName` in `hooks/records.ts`); the capture
check counts the names this function would change.

The rule is by general category, not `str.isprintable`: unassigned code points (Cn) are kept, so Python's and
JavaScript's Unicode versions cannot disagree about a name the plugin just recorded, except the fixed list
`_HIDDEN_RANGES` of unassigned or default-ignorable code points that could carry hidden text (U+034F, U+115F-U+1160,
U+17B4-U+17B5, U+180B-U+180F, U+2065, U+2800, U+3164, U+FFA0, U+FFF0-U+FFF8, U+11D45, U+11D97, U+13441-U+13442, U+16FE4, U+1D159,
the 38 Duployan letters U+1BC11-U+1BC7B listed in `_HIDDEN_RANGES` (no ink in a non-shaping terminal), U+E0000, U+E0002-U+E001F, U+E0080-U+E0FFF: each is invisible, so a run of them spells text in a base-N code, and one of them
under the kept U+FE0E and U+FE0F makes three values: the Braille blank U+2800, the Egyptian blanks, the Khitan filler, the
musical null notehead and the two Gondi viramas, which are blank by design or have no outline in the fonts that carry them) and the variation selectors U+E0100-U+E01EF, which go.
The Mongolian free variation selectors U+180B-U+180D and U+180F go too, so a Mongolian word loses the exact glyph
shape they chose (the letters stay). The list is fixed, so a newer Unicode version changes nothing. What is dropped (Cc, Cf,
Cs, Co, Zl and Zp) is fixed in practice, with these exceptions, which keep a legitimate name whole:

- every Zs (NBSP, the em and ideographic spaces), the line and paragraph separators (Zl, Zp) and the whitespace
  controls (tab, newline, carriage return, vertical tab, form feed, U+001C-U+001F, U+0085) become one ASCII space, and a run of spaces becomes one, so
  two words never merge;
- ZWJ (U+200D) and ZWNJ (U+200C) stay between two ordinary characters (a Persian or Hindi word, an emoji
  sequence) and go anywhere else;
- the tag characters stay only as one of the three subdivision flags: U+1F3F4, then the tags that spell gbeng,
  gbsct or gbwls (U+E0061-U+E007A), then U+E007F (England, Scotland, Wales). Any other tag run could spell hidden
  text, in one flag or in a chain of flags, and goes;
- U+FE0E and U+FE0F (the text and emoji variation selectors) stay only as the one character right after an
  ordinary kept character that is no variation selector (an emoji with VS16); U+FE00-U+FE0D, a second selector and
  a selector after anything dropped, spaced or at the start go: a run of them could spell hidden text.

Two distinct names may still clean to the same text; that is accepted, with no suffix. Both sides scan the first
`4 * MAX_NAME_CHARS` code points and cut the cleaned name, then clean the cut once more, so a cut never leaves
a joiner at the end or a flag without its end tag. The shared case table is `plugin/tests/nameCasesTable.ts`.
"""

from __future__ import annotations

import unicodedata
from bisect import bisect_right

MAX_NAME_CHARS = 64  # same cap as the plugin's `MAX_TYPE_CHARS`
_SCAN_CHARS = 4 * MAX_NAME_CHARS  # only this much of an input is looked at, so a megabyte name costs the same
# Unassigned or default-ignorable code points that stay out of a name: each could carry one invisible value. Fixed
# ranges (inclusive), not a category test, so Python's and JavaScript's Unicode versions agree. The variation
# selectors U+E0100-U+E01EF are in the list; U+FE00-U+FE0F need their context: `_context_kept`.
_HIDDEN_RANGES = (  # keep equal to HIDDEN_RANGES in hooks/records.ts
    (0x034F, 0x034F),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x2065, 0x2065),
    (0xFFF0, 0xFFF8),
    (0xE0000, 0xE0000),
    (0xE0002, 0xE001F),
    (0xE0080, 0xE0FFF),
    (0x3164, 0x3164),
    (0xFFA0, 0xFFA0),
    (0x2800, 0x2800),
    (0x11D45, 0x11D45),
    (0x11D97, 0x11D97),
    (0x13441, 0x13442),
    (0x16FE4, 0x16FE4),
    (0x1D159, 0x1D159),
    (0x1BC11, 0x1BC18),
    (0x1BC1D, 0x1BC26),
    (0x1BC2B, 0x1BC2F),
    (0x1BC39, 0x1BC39),
    (0x1BC42, 0x1BC42),
    (0x1BC4C, 0x1BC4E),
    (0x1BC53, 0x1BC53),
    (0x1BC56, 0x1BC56),
    (0x1BC58, 0x1BC5A),
    (0x1BC60, 0x1BC60),
    (0x1BC67, 0x1BC69),
    (0x1BC7B, 0x1BC7B),
)
# `_hidden` looks a code point up in these two tuples: the ranges by start, so the test is one bisection, not a scan of
# every range per character. The ranges do not overlap (a test pins that), so only the range just before a code
# point can hold it.
_SORTED_RANGES = tuple(sorted(_HIDDEN_RANGES))
_RANGE_STARTS = tuple(low for low, _ in _SORTED_RANGES)
_RANGE_ENDS = tuple(high for _, high in _SORTED_RANGES)
_VARIATION_FIRST = 0xFE00
_VARIATION_LAST = 0xFE0F
_VARIATION_KEPT = frozenset("\ufe0e\ufe0f")  # the only selectors that can stay, after a base character
_DROPPED = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp", "Zs"})
_SPACE_CONTROLS = frozenset("\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f\x85\u2028\u2029")
_JOINERS = frozenset("‌‍")
_FLAG = "\U0001f3f4"
_TAG_FIRST = "\U000e0020"
_TAG_END = "\U000e007f"
# The only tag sequences that stay: U+1F3F4, the tags of one of these three subdivision ids (England, Scotland,
# Wales), and U+E007F. Any other tag run could carry hidden text, so it does not stay.
_SUBDIVISION_IDS = frozenset({"gbeng", "gbsct", "gbwls"})
_SUBDIVISION_TAGS = frozenset(chr(c) for c in range(0xE0061, 0xE007B))

# What `_kind` says of a character: it stays, becomes a space, is a joiner or a tag that stays only in
# context, or goes.
_KEEP, _SPACE, _JOINER, _TAG, _DROP, _VARIATION = "k", "s", "j", "t", "x", "v"


def _hidden(char: str) -> bool:
    """Whether `char` is in the fixed list of code points that never stay: `_HIDDEN_RANGES`."""
    code = ord(char)
    at = bisect_right(_RANGE_STARTS, code) - 1
    return at >= 0 and code <= _RANGE_ENDS[at]


def _plain(text: str) -> bool:
    """Whether `text` is printable ASCII only (U+0020-U+007E): the rule keeps every such character where it stands,
    and no joiner, tag or variation selector is among them, so the per-character rule has nothing to decide. Only an
    exact `str` counts: a non-string or a subclass (whose `isascii` or `replace` may say anything) goes through the
    per-character rule, which gives the result and the error it always did."""
    return type(text) is str and text.isascii() and text.isprintable()


def _keeps(char: str) -> bool:
    """Whether `char` can stay in text on its own: a space only as U+0020, and none of the control, format,
    surrogate, private-use or separator categories. A joiner or a tag needs its context: `_context_kept`."""
    if _hidden(char) or _VARIATION_FIRST <= ord(char) <= _VARIATION_LAST:
        return False
    return char == " " or unicodedata.category(char) not in _DROPPED


def _kind(char: str) -> str:
    """What the rule does with `char` before its neighbours are looked at."""
    if char == " " or char in _SPACE_CONTROLS:
        return _SPACE
    if char in _JOINERS:
        return _JOINER
    if _TAG_FIRST <= char <= _TAG_END:
        return _TAG
    if _VARIATION_FIRST <= ord(char) <= _VARIATION_LAST:
        return _VARIATION
    category = unicodedata.category(char)
    if category == "Zs":
        return _SPACE
    return _DROP if _hidden(char) or category in _DROPPED else _KEEP


def _context_kept(chars: list[str], kinds: list[str]) -> list[bool]:
    """For each character, whether it is a joiner, a tag or a variation selector the rule keeps where it stands: a
    joiner with an ordinary character on each side, the tags of a subdivision flag (one of `_SUBDIVISION_IDS`, then
    U+E007F), U+FE0E or U+FE0F right after an ordinary kept character."""
    stays = [False] * len(chars)
    for i, kind in enumerate(kinds):
        if kind == _JOINER:
            # a variation selector kept just before it counts as the ordinary character it follows (emoji + VS16 + ZWJ)
            stays[i] = (
                0 < i < len(chars) - 1
                and (kinds[i - 1] == _KEEP or (kinds[i - 1] == _VARIATION and stays[i - 1]))
                and kinds[i + 1] == _KEEP
            )
        elif kind == _VARIATION:
            stays[i] = chars[i] in _VARIATION_KEPT and i > 0 and kinds[i - 1] == _KEEP
        elif kind == _KEEP and chars[i] == _FLAG:
            end = i + 1
            while end < len(chars) and chars[end] in _SUBDIVISION_TAGS:
                end += 1
            spelled = "".join(chr(ord(c) - 0xE0000) for c in chars[i + 1 : end])
            if spelled in _SUBDIVISION_IDS and end < len(chars) and chars[end] == _TAG_END:
                stays[i + 1 : end + 1] = [True] * (end - i)
    return stays


def _clean_once(text: str) -> str:
    """`text` with the rule applied, not yet cut: dropped characters gone, spaces and their runs one space,
    joiners and tags only where they belong, no space at either end."""
    if _plain(text):  # only spaces are in question: a run becomes one, none stays at either end
        return " ".join(text.split())
    chars = list(text)
    kinds = [_kind(c) for c in chars]
    stays = _context_kept(chars, kinds)
    out: list[str] = []
    for char, kind, stay in zip(chars, kinds, stays, strict=True):
        if kind == _KEEP or stay:
            out.append(char)
        elif kind == _SPACE and out and out[-1] != " ":
            out.append(" ")
    return "".join(out).rstrip(" ")


def clean_name(value: object) -> str | None:
    """`value` as a printable one-line name of at most `MAX_NAME_CHARS` characters, or None when it is not a
    string or nothing printable is left. The module text says what is dropped, spaced and kept."""
    if not isinstance(value, str):
        return None
    cut = _clean_once(value[:_SCAN_CHARS])[:MAX_NAME_CHARS]
    kept = _clean_once(cut)  # the cut can leave a joiner at the end or a flag without its end tag
    return kept or None


def clean_line(value: str, limit: int | None = None) -> str:
    """`value` as one printable line by the rule of a name, not cut to `MAX_NAME_CHARS`: for text that is longer
    than a name (a tool's input or error text, a card's status). The whole of `value` is read, so no hidden run can
    hide behind a cut; with `limit`, the cleaned text is cut to it and cleaned once more, like `clean_name`."""
    flat = _clean_once(value)
    return _clean_once(flat[:limit]) if limit is not None and len(flat) > limit else flat


def clean_name_or(value: object, fallback: str = "?") -> str:
    """`clean_name`, or `fallback` for a value that has no printable name."""
    return clean_name(value) or fallback


def agent_label(value: object, default: str) -> str:
    """The label of an agent in a view: `default` when `value` is missing or empty (the main loop), else the
    cleaned name, or `?` when nothing printable is left. A number is read as its text, like `str(value)`."""
    if value is None or value == "":
        return default
    return clean_name_or(value if isinstance(value, str) else str(value))


SUBAGENT_NAMED_MAIN = "main (subagent)"  # what a custom agent called `main` is shown as


def subagent_label(value: object, default: str) -> str:
    """`agent_label` for a subagent. A custom agent may be named `main` (any case, or spelled with characters the
    cleaning drops): shown as itself it would merge into a report's main row, so it gets `SUBAGENT_NAMED_MAIN`.
    A name equal to a built-in type stays: that is the type's own name."""
    label = agent_label(value, default)
    return SUBAGENT_NAMED_MAIN if label.casefold() == "main" else label


def name_is_clean(value: object) -> bool:
    """Whether `value` is a string `clean_name` would leave as it is (a non-string or an empty string is not
    a name to print: clean)."""
    return not isinstance(value, str) or value == "" or clean_name(value) == value


def printable_line(text: str) -> str:
    """`text` with every character `_keeps` refuses replaced by `?`, newline and tab included: one line of
    printable characters of the same length. Unassigned code points (Cn) stay, as in a name, except the fixed
    list of a name; a variation selector stays where a name keeps it."""
    if _plain(text):
        return text
    chars = list(text)
    stays = _context_kept(chars, [_kind(c) for c in chars])
    return "".join(
        c if _keeps(c) or (stay and c in _VARIATION_KEPT) else "?" for c, stay in zip(chars, stays, strict=True)
    )


def model_label(model: str) -> str:
    """A model id for a text report: every character `safe_name` refuses (a newline, an escape, a bidi
    control, an odd space) becomes `?`, so an id from a transcript or a `.meta.json` cannot add a line or send
    a terminal escape, and one over `MAX_NAME_CHARS` is cut with an ellipsis so it cannot take a row's
    width. A real id is far shorter."""
    shown = printable_line(model[: MAX_NAME_CHARS + 1])
    return shown if len(shown) <= MAX_NAME_CHARS else shown[: MAX_NAME_CHARS - 1] + "…"


def printable_text(text: str) -> str:
    """`text` with every character a terminal or a model could read as a command replaced by `?`: all but
    newline, tab and the ones a name may keep. It cannot stop a newline: a name is cleaned at its source. The last line of defence for output handed on (the usage-reflection
    runner), after the views have cleaned the names they print."""
    # newline and tab stay, so they do not count; `replace` is reached for an exact `str` only
    if type(text) is str and _plain(text.replace("\n", "").replace("\t", "")):
        return text
    chars = list(text)
    stays = _context_kept(chars, [_kind(c) for c in chars])
    return "".join(c if c in "\n\t" or _keeps(c) or stay else "?" for c, stay in zip(chars, stays, strict=True))


def one_line(text: str) -> str:
    """`printable_text` on one line: a newline, which it keeps, is shown as the two characters `\\n`. For a name or
    path that goes into a line of its own (`source: ...`), where a newline would start a forged line the next
    reader (the pane, a model) takes for output."""
    return printable_text(text).replace("\n", "\\n")


def positive_int(text: str) -> int:
    """An argparse `type=` for a whole number of 1 or more (argparse is imported on refusal only: the appenders load this module)."""
    import argparse  # noqa: PLC0415  (kept off the appender hot path)

    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {text!r}")
    return value
