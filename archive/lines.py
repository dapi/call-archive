"""Line coordinates refer to unmodified decoded text, including its terminators."""

from bisect import bisect_right
from itertools import accumulate


def line_ends(text):
    return list(accumulate(map(len, text.splitlines(keepends=True))))


def covering_lines(ends, start, end):
    """Smallest inclusive, 1-based line range containing [start, end)."""
    return bisect_right(ends, start) + 1, bisect_right(ends, end - 1) + 1


def read_lines(text, first, last, *, lf_only=False):
    if lf_only:
        # Old search URLs were numbered using LF alone, unlike legacy path URLs.
        ends = [i + 1 for i, char in enumerate(text) if char == "\n"]
    else:
        ends = line_ends(text)
    if first > len(ends) + 1:
        return ""
    start = ends[first - 2] if first > 1 else 0
    end = ends[last - 1] if last is not None and last <= len(ends) else len(text)
    if lf_only:
        # The old indexer discarded every trailing LF when computing the end
        # line. The URL cannot say how many were in the chunk; retain the full
        # adjacent LF run, but never include text from the next line.
        while end < len(text) and text[end] == "\n":
            end += 1
    return text[start:end]
