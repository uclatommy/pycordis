"""The glob rules that decide which entries below a watch a filter keeps."""

import json
import posixpath
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Self

from ._watcher import WatchFilter

type _Predicate = Callable[[str], bool]

# The characters that open a glob construct inside a pattern.
_GLOB_CHARACTERS = frozenset("*?[")
# The characters of a class body that a regular expression reads with a meaning
# of their own.
_CLASS_ESCAPES = frozenset("\\]^[")

# One path segment at a time, rejecting a name that starts with a dot. A glob
# reaches a dotted name only where the pattern names the dot.
_NOT_DOTTED = r"(?!\.)(?:(?!(?:^|/)\.).)*"
_NO_DOT = r"(?!\.)"
_NON_SEPARATOR = r"[^/]"
_NON_SEPARATOR_NO_DOT = r"[^./]"


def compile_filter(filter: WatchFilter) -> Callable[[str, bool], bool]:
    r"""Turn a watch filter into the predicate that gives the keep rules.

    A provider calls the predicate for each entry at or below a watched
    directory before it serves that entry. The predicate takes the path of the
    entry relative to the watched directory, with `/` as the separator, and a
    flag that says whether the entry is a directory, and returns whether the
    filter keeps the entry. A provider built on `FsProvider` compiles the
    filter of a watch this way; a watch keeps the filter as its caller gave it,
    so that each provider compiles it once, for its own watch.

    A callable filter is a predicate of the same shape as the result. It
    decides one entry, and the result also asks it about each directory above
    the entry. A sequence of patterns follows these rules, the same for a file
    and for a directory:

    - A pattern selects a path that matches it as a whole. `*` matches any run
      of characters within one path segment, `?` matches one character, and
      `[abc]` or `[a-z]` matches one character of the set.
    - `**` as a whole segment matches any run of whole path segments, including
      no segment. `src/**/*.py` selects `src/a.py` and `src/deep/a.py`, and
      `**/*.md` selects `a.md`.
    - `[!abc]` matches one character outside the set. `\` makes the character
      after it an ordinary character, so `log\[0\]/a.py` names the directory
      `log[0]`.
    - A pattern that starts with `!` excludes what it matches. The last
      pattern that matches the entry, or one of the entry's ancestor
      directories, decides it.
    - A name that starts with a dot is kept where a pattern names the dot, so
      `**/*.py` does not select `.cache/a.py`, while `**/.*` does.
    - An entry is kept only if each directory above it is kept. `["**/*.py",
      "!build"]` keeps `a.py` and drops `build/a.py`, because `build` is
      dropped.
    - A directory is kept when an including pattern after the last match can
      select that directory or something below it. That descent test lets a
      watch reach `pkg/a/b.py`, which no pattern names directly, through the
      directory `pkg/a`.

    The syntax is the glob syntax above, and nothing else. A brace group such
    as `{a,b}`, a group such as `@(a|b)`, a POSIX class name such as
    `[[:alpha:]]`, and a `[` that no `]` closes name themselves. A name that
    carries a `*`, a `?`, a `[`, or a backslash needs a backslash before it.

    Args:
        filter: The filter of a watch: a sequence of glob patterns, or a
            predicate of the same shape as the result.

    Returns:
        A predicate on the relative path of an entry and whether it is a
        directory.

    Raises:
        TypeError: If `filter` is a plain string, if an entry is not a string,
            or if an entry is an absolute path or names a parent of the
            watched directory with `..`.

    Examples:
        ```python
        >>> keep = compile_filter(["**/*.py", "!src/test-*.py"])
        >>> keep("src/app.py", False)  # the including pattern matches
        True
        >>> keep("src/test-app.py", False)  # the later pattern matches
        False
        >>> keep("src/util", True)  # the including pattern can lead below
        True
        >>> keep("notes.md", False)  # no pattern matches
        False
        >>> keep = compile_filter(["**/*.py", "!build"])
        >>> keep("build/gen.py", False)  # the directory above is dropped
        False
        ```
    """
    if callable(filter):
        return _keeping_ancestors(filter)
    if isinstance(filter, str):
        raise TypeError(
            "a filter is a sequence of patterns or a callable, not a string"
        )
    rules = [_Rule.read(entry) for entry in filter]
    return _keeping_ancestors(
        lambda path, is_directory: _decide(rules, path, is_directory)
    )


def _keeping_ancestors(
    decide: Callable[[str, bool], bool],
) -> Callable[[str, bool], bool]:
    """Wrap `decide` so that it keeps a path only if it keeps each directory above it.

    A provider whose observer reports every path of a tree, and does not skip a
    rejected directory, asks about paths below that directory. This wrapper is
    the one place that gives those paths the answer of their directory.
    """

    def keep(path: str, is_directory: bool) -> bool:
        return all(decide(ancestor, True) for ancestor in _ancestors(path)) and decide(
            path, is_directory
        )

    return keep


def _ancestors(path: str) -> Iterator[str]:
    """Give the directories above `path`, the outermost first."""
    end = path.find("/")
    while end > 0:
        yield path[:end]
        end = path.find("/", end + 1)


@dataclass(frozen=True, slots=True)
class _Rule:
    """One filter entry, and what it means for a directory."""

    negated: bool
    match: _Predicate
    # The leading directories that every match shares, or "" when a match can
    # start anywhere below the watched directory.
    base: str

    @classmethod
    def read(cls, entry: object) -> Self:
        """Read one filter entry.

        Args:
            entry: The entry of the sequence, which must be a pattern.

        Returns:
            The rule that the entry gives.

        Raises:
            TypeError: If the entry is not a string, or leads outside the
                watched directory.
        """
        if not isinstance(entry, str):
            raise TypeError(f"a filter entry is a string, not {type(entry).__name__}")
        negated = entry.startswith("!")
        pattern = posixpath.normpath(entry[1:] if negated else entry)
        if posixpath.isabs(pattern) or ".." in pattern.split("/"):
            raise TypeError(
                f"filter entry {json.dumps(entry)} leads outside the watched directory"
            )
        # "." names the watched directory itself, and no entry below it bears
        # that name, so the pattern is true wherever it is asked.
        if pattern == ".":
            return cls(negated, _keep_any, "")
        return cls(negated, _matcher(pattern), _common_base(pattern))


def _keep_any(path: str) -> bool:
    return True


def _decide(rules: list[_Rule], path: str, is_directory: bool) -> bool:
    """Say whether the rules keep the entry at `path`."""
    index = _last_match(rules, path)
    if index >= 0 and not rules[index].negated:
        return True
    return is_directory and _leads_below(rules[index + 1 :], path)


def _last_match(rules: list[_Rule], path: str) -> int:
    """The index of the last rule that matches `path` or an ancestor, or -1."""
    for index in range(len(rules) - 1, -1, -1):
        rule = rules[index]
        if _matches_upward(rule.match, path):
            return index
    return -1


def _matches_upward(match: _Predicate, path: str) -> bool:
    """Say whether `match` holds for `path` or for one of its ancestors."""
    end = len(path)
    while end > 0:
        if match(path[:end]):
            return True
        end = path.rfind("/", 0, end)
    return False


def _leads_below(rules: list[_Rule], path: str) -> bool:
    """Say whether one of the rules can select `path` or something below it."""
    return any(
        not rule.negated
        and (_at_or_below(path, rule.base) or _at_or_below(rule.base, path))
        for rule in rules
    )


def _at_or_below(path: str, prefix: str) -> bool:
    """Say whether `path` is `prefix`, or lies below it."""
    return not prefix or path == prefix or path.startswith(prefix + "/")


def _common_base(pattern: str) -> str:
    """The directories before the first glob part of the pattern.

    The name is what a match shares at every level. Escapes are removed,
    because the name is compared with real paths.
    """
    segments = pattern.split("/")
    for index, segment in enumerate(segments):
        if _is_glob(segment):
            return "/".join(_unescape(name) for name in segments[:index])
    return _unescape(pattern)


def _is_glob(segment: str) -> bool:
    """Say whether the segment opens a glob construct."""
    index = 0
    while index < len(segment):
        if segment[index] == "\\":
            index += 2
        elif segment[index] in _GLOB_CHARACTERS:
            return True
        else:
            index += 1
    return False


def _unescape(name: str) -> str:
    """Remove the backslashes that escape characters of `name`."""
    return re.sub(r"\\(.)", r"\1", name)


def _matcher(pattern: str) -> _Predicate:
    """Compile one pattern into a predicate on a whole relative path."""
    return re.compile(_regular_expression(pattern)).fullmatch


def _regular_expression(pattern: str) -> str:
    """Translate one pattern into a regular expression."""
    segments = _collapse_globstars(pattern.split("/"))
    parts: list[str] = []
    for index, segment in enumerate(segments):
        if segment == "**":
            parts.append(_globstar(len(segments), index))
        else:
            # A `**` segment carries the separator that follows it.
            if 0 < index and segments[index - 1] != "**":
                parts.append("/")
            parts.append(_segment_expression(segment))
    return "".join(parts)


def _collapse_globstars(segments: list[str]) -> list[str]:
    """Drop the `**` segments that a neighbouring `**` segment already covers."""
    return [
        segment
        for index, segment in enumerate(segments)
        if segment != "**" or index == 0 or segments[index - 1] != "**"
    ]


def _globstar(count: int, index: int) -> str:
    """The expression for the `**` segment at `index` of `count` segments."""
    if index == 0:
        # A leading `**` also matches no directory at all.
        return _NOT_DOTTED if count == 1 else f"(?:{_NOT_DOTTED}/)?"
    if index + 1 == count:
        # A trailing `**` also matches the directory above it.
        return f"(?:/{_NOT_DOTTED})?"
    return f"/(?:{_NOT_DOTTED}/)?"


def _segment_expression(segment: str) -> str:
    """Translate one segment, which holds no whole `**` segment."""
    parts: list[str] = []
    # At the start of a segment, a glob does not match a leading dot.
    at_start = True
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "\\":
            escaped = segment[index + 1] if index + 1 < len(segment) else "\\"
            parts.append(re.escape(escaped))
            index += 2
        elif char == "*":
            while index < len(segment) and segment[index] == "*":
                index += 1
            parts.append((_NO_DOT if at_start else "") + _NON_SEPARATOR + "*")
        elif char == "?":
            parts.append(_NON_SEPARATOR_NO_DOT if at_start else _NON_SEPARATOR)
            index += 1
        elif char == "[":
            body, index = _class_expression(segment, index)
            parts.append(body)
        else:
            parts.append(re.escape(char))
            index += 1
        at_start = False
    return "".join(parts)


def _class_expression(segment: str, start: int) -> tuple[str, int]:
    """Read the bracket expression of `segment` at `start`.

    Returns:
        The character class as a regular expression, and the offset of the
        character after the expression. An unterminated `[` gives a class that
        holds one `[`, and ends after it.
    """
    index = start + 1
    negated = segment[index : index + 1] == "!"
    if negated:
        index += 1
    body_start = index
    if segment[index : index + 1] == "]":
        # A `]` that opens the characters of a class is one of them.
        index += 1
    while index < len(segment) and segment[index] != "]":
        index += 2 if segment[index] == "\\" else 1
    if index == len(segment):
        return r"\[", start + 1
    body = _class_characters(segment[body_start:index])
    if negated:
        # A class that excludes characters also excludes the separator, so it
        # does not span two segments.
        body += "/"
    return f"[{'^' if negated else ''}{body}]", index + 1


def _class_characters(body: str) -> str:
    r"""Read the characters of a class body for the regular expression.

    A `-` outside the escapes keeps its meaning of a range, so `a-z` survives.
    """
    characters: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\" and index + 1 < len(body):
            char = body[index + 1]
            index += 1
        characters.append("\\" + char if char in _CLASS_ESCAPES else char)
        index += 1
    return "".join(characters)
