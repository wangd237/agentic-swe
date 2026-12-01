"""Preserve physical line endings while accepting normalized tool text."""

from bisect import bisect_left
from collections import Counter
from difflib import SequenceMatcher
import re

_NEWLINE = re.compile(r"\r\n|\r|\n")


def normalize_newlines(text: str) -> str:
    return _NEWLINE.sub("\n", text)


def replace_normalized_span(original: str, start: int, end: int, replacement: str) -> str:
    """Offsets refer to LF-normalized text; preserve all bytes outside the span."""
    endings = list(_NEWLINE.finditer(original))
    extra_positions = [m.start() - i for i, m in enumerate(
        m for m in endings if m.group() == "\r\n"
    )]
    raw_start = start + bisect_left(extra_positions, start)
    raw_end = end + bisect_left(extra_positions, end)
    matched = [m.group() for m in endings if raw_start <= m.start() < raw_end]
    following = next((m.group() for m in endings if m.start() >= raw_end), None)
    preceding = next((m.group() for m in reversed(endings) if m.end() <= raw_start), None)
    fallback = matched[-1] if matched else following or preceding or "\n"
    styles = iter(matched)
    replacement = _NEWLINE.sub(lambda _: next(styles, fallback), replacement)
    return original[:raw_start] + replacement + original[raw_end:]


def preserve_write_newlines(original: str, replacement: str) -> str:
    """Use the existing convention; keep unchanged lines in mixed-ending files."""
    endings = [m.group() for m in _NEWLINE.finditer(original)]
    if not endings:
        return replacement
    dominant = Counter(endings).most_common(1)[0][0]
    normalized = normalize_newlines(replacement)
    if len(set(endings)) == 1:
        return normalized.replace("\n", dominant)

    old_lines = normalize_newlines(original).split("\n")
    new_lines = normalized.split("\n")
    styles = [dominant] * (len(new_lines) - 1)
    for old_start, new_start, size in SequenceMatcher(
        None, old_lines, new_lines, autojunk=False
    ).get_matching_blocks():
        for offset in range(size):
            old_index, new_index = old_start + offset, new_start + offset
            if old_index < len(endings) and new_index < len(styles):
                styles[new_index] = endings[old_index]
    return "".join(line + ending for line, ending in zip(new_lines, styles)) + new_lines[-1]
