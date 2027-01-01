"""Where a block of an agent's message ends: never at a line inside a fenced code block, where `# build` is a comment
and not a heading. The one place the block parsers that stop at a heading look for it."""

from __future__ import annotations

import re
from collections.abc import Iterator

_FENCE = re.compile(r"[ \t]*(`{3,}(?=[^`]*$)|~{3,})(.*)$")


def mask(text: str) -> str:
    """`text` with every fenced code block (its fence lines too) blanked: same length, same line breaks, so a position
    or a line number in it is one in `text`. A fence that is never closed blanks nothing, or a stray one would hide
    the rest of the message."""
    lines = text.splitlines(keepends=True)
    bare = text.splitlines()
    for start, end, _ in _fences(bare):
        if end is not None:
            for j in range(start, end + 1):
                lines[j] = " " * len(bare[j]) + lines[j][len(bare[j]) :]
    return "".join(lines)


def _fences(bare: list[str]) -> Iterator[tuple[int, int | None, str]]:
    """Each fence that opens a block in the lines `bare`: (its line, the closing line or None, the fence)."""
    i = 0
    while i < len(bare):
        opened = _FENCE.match(bare[i])
        if opened:
            fence = opened.group(1)
            closing = re.compile(rf"[ \t]*{fence[0]}{{{len(fence)},}}[ \t]*$")
            end = next((j for j in range(i + 1, len(bare)) if closing.match(bare[j])), None)
            yield i, end, fence
            if end is not None:
                i = end
        i += 1


def headers_outside(header: re.Pattern, text: str) -> tuple[list[re.Match], bool]:
    """(the matches of `header` in `text` that are not inside a fenced code block, True). (Every match, False) when one
    is inside a block but the fences do not pair up, so it may be no quote at all: some fence is never closed, or that
    block holds a line that itself opens a fence (a stray fence closed by a later block's closing one)."""
    found = list(header.finditer(text))
    seen = mask(text)
    hidden = [m for m in found if seen[m.start()] != text[m.start()]]
    if not hidden:
        return found, True
    bare = text.splitlines()
    quoted = {len(text[: m.start()].splitlines()) for m in hidden}  # a match starts a line
    for start, end, fence in _fences(bare):
        nested = end is not None and any(start < n < end for n in quoted) and any(
            (inner := _FENCE.match(line)) and inner.group(1).startswith(fence) for line in bare[start + 1 : end])
        if end is None or nested:
            return found, False
    return [m for m in found if m not in hidden], True


def headers(header: re.Pattern, text: str) -> list[re.Match]:
    """The headers that start a block: not one quoted inside another block's fenced code. All of them when every one is
    quoted (the agent fenced its whole answer) or the fences do not pair up."""
    return headers_outside(header, text)[0] or list(header.finditer(text))


def block_after(header: re.Match, end: re.Pattern) -> str:
    """The text after `header` (a match in the whole message) up to the first match of `end` outside a fenced code
    block. A block the agent quoted in a fence, header and all, ends at the first match of `end` as written."""
    text = header.string
    seen = mask(text)
    if seen[header.start()] != text[header.start()]:
        seen = text
    stop = end.search(seen, header.end())
    return text[header.end() : stop.start() if stop else len(text)]


def lines_after(text: str, start: int) -> list[tuple[str, str]]:
    """The lines after line `start` (a block's header) as (line, what to test for the block's end): the second is
    blank inside a fenced code block, unless the header is itself quoted in one."""
    lines = text.splitlines()
    seen = mask(text).splitlines()
    if seen[start] != lines[start]:
        seen = lines
    return list(zip(lines[start + 1 :], seen[start + 1 :]))
