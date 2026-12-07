"""Credential and secret masking for CLI output tails, error lines, and reviewer records.

Masking is a shape-based filter applied before truncation. Control sequences,
invalid UTF-8 bytes, and unseen characters are read both closed and as spaces so
an injected control sequence inside a credential cannot defeat a mask.
"""
from __future__ import annotations

import itertools
import re

TAIL = 8 * 1024
DEFAULT_LINES = 6
DEFAULT_LINE_LEN = 200
DEFAULT_TOTAL_LEN = 800
LEFT_OUT = "[left out]"
CUT = " [cut]"

CONTROL = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[ -/]+[0-~]|\x1b[@-Z\\-_]"
)
NO_TEXT = "\ufffd"
BREAK = re.compile(r"\r\n|\n|\r")
MARK = "\x00"
PARTED = "\x01"
GAP = "\x02"
PLACE = re.compile("[" + PARTED + GAP + "]+")
BESIDE = re.compile("[ " + PARTED + GAP + "]* [ " + PARTED + GAP + "]*")
PARTS = 8
WORK = 256 * 1024

UNSEEN = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\U000e0100-\U000e01ef]"
)

SECRET_NAME = r"(?:key|token|secret|password|passwd|credential|cookie)"
HEAD = r"(?:\\*[\"'])?\s*[:=]\s*"
AUTHORIZATION = re.compile(r"(?i)\b(?:proxy-)?authorization" + HEAD)
COOKIE = re.compile(r"(?i)\b(?:set-)?cookie" + HEAD)
ASSIGNED = re.compile(r"(?i)" + SECRET_NAME + HEAD)
# Space-separated CLI flags such as: --password hunter2, --api-key "my secret", --token abc123
FLAG_SECRET = re.compile(r"(?i)(?:^|(?<=\s))--[a-z0-9_-]*" + SECRET_NAME + r"\s+")

OPEN = re.compile(r"(\\*)([\"'])")
SCHEME = re.compile(r"(?i)(?:(?:bearer|basic|digest|token)\s+)?")
EVERYTHING = re.compile(r"[^\x00]+")
WORD = re.compile(r"(?:[^\s\"',{}&\\\x00]|\\(?![\"']))+")
# Unquoted shell argument value following a secret CLI flag: consume full non-whitespace token (including commas/braces).
FLAG_VALUE = re.compile(r"[^\s\"'\x00]+")
QUOTED_FLAG_SECRET = re.compile(r"(?i)((?<=[\"'])--[a-z0-9_-]*" + SECRET_NAME + r"\s+)" + FLAG_VALUE.pattern)
BEARER = re.compile(
    r"\b((?i:bearer|basic)\s+)(?![A-Za-z][a-z]*(?![A-Za-z0-9._~+/=-]))[A-Za-z0-9._~+/=-]{8,}"
)
URL = re.compile(r"://[^/\s:@\x00]+:[^/\s@\x00]+@")
KNOWN = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-|sk_|ghp_|gho_|github_pat_|xox|AKIA|AIza|eyJ)[A-Za-z0-9_.=+/-]{8,}"
)
RUN = re.compile(r"[A-Za-z0-9+=_-]{32,}")
DANGLE_TAIL = re.compile(r"(?:[\"']\s*)?\\?\s*\Z")
YAML_BLOCK = re.compile(
    r"(?i)(?:(?:proxy-)?authorization|" + SECRET_NAME + r')(?:\\*["\'])?\s*:(?:(?:\s+(?:&\S+|!\S+)){1,2}\s+|\s*)[|>](?:[+-][1-9]?|[1-9][+-]?)?(?:\s+#.*)?\s*\Z'
)


def _closes(line: str, begin: int, quote: str, depth: int) -> int:
    at = begin
    while True:
        at = line.find(quote, at)
        if at < 0:
            return len(line)
        before = at
        while before > begin and line[before - 1] == "\\":
            before -= 1
        if at - before <= depth:
            return before
        at += 1


def _is_dangle_rest(text: str, pos: int, scheme: bool) -> bool:
    if DANGLE_TAIL.match(text, pos) is not None:
        return True
    if not scheme:
        return False
    padded = text[pos:] + " "
    m = SCHEME.match(padded)
    return bool(m and m.end() > 0 and DANGLE_TAIL.match(padded, m.end()))


def _after(line: str, head: re.Pattern[str], scheme: bool, rest: re.Pattern[str]) -> tuple[str, bool]:
    out: list[str] = []
    at = 0
    dangles = False
    while True:
        found = head.search(line, at)
        if found is None:
            break
        begin = found.end()
        opened = OPEN.match(line, begin)
        if opened is not None:
            begin = opened.end()
        pos0 = begin
        if scheme:
            begin = SCHEME.match(line, begin).end()  # type: ignore[union-attr]
        if opened is not None:
            end = _closes(line, begin, opened.group(2), len(opened.group(1)))
        else:
            value = rest.match(line, begin)
            if value is None:
                dangles = dangles or _is_dangle_rest(line, pos0, scheme)
                out.append(line[at:found.end()])
                at = found.end()
                continue
            end = value.end()
        dangles = dangles or (end == len(line) and _is_dangle_rest(line, pos0, scheme))
        out.append(line[at:begin] + MARK)
        at = end
    out.append(line[at:])
    return "".join(out), dangles


def _wordlike(run: str) -> bool:
    return all(
        len(piece) <= 24 and (len(piece) <= 4 or piece.isalpha() or piece.isdigit())
        for piece in re.split(r"[-_=]", run)
    )


def _finish(line: str) -> str:
    line = KNOWN.sub(MARK, line)
    line = RUN.sub(lambda m: m.group() if _wordlike(m.group()) else MARK, line)
    return re.sub(MARK + r"(?:\s*" + MARK + r")*", LEFT_OUT, line)


def _masked(line: str) -> tuple[str, bool, str]:
    line, d1 = _after(line, AUTHORIZATION, True, EVERYTHING)
    line, d2 = _after(line, COOKIE, False, EVERYTHING)
    line = BEARER.sub(r"\1" + MARK, line)
    line, d3 = _after(line, ASSIGNED, False, WORD)
    line, d4 = _after(line, FLAG_SECRET, False, FLAG_VALUE)
    d5 = any(m.end() == len(line) + 1 for m in FLAG_SECRET.finditer(line + " "))
    line = URL.sub("://" + MARK + "@", line)
    quoted = QUOTED_FLAG_SECRET.sub(r"\1" + MARK, line)
    out = _finish(quoted)
    base = out if quoted == line else _finish(line)
    return out, (d1 or d2 or d3 or d4 or d5), base


def _placed(line: str) -> str:
    line = "".join(c if c.isprintable() or c == PARTED else " " if c.isspace() else GAP for c in line)
    line = PLACE.sub(lambda run: GAP if GAP in run.group() else PARTED, line).strip(" " + PARTED + GAP)
    return BESIDE.sub(" ", line)


def _marked(text: str) -> str:
    text = text.replace(PARTED, GAP)
    return UNSEEN.sub(GAP, CONTROL.sub(PARTED, text).replace(NO_TEXT, PARTED))


def _read_line(line: str, work: int = 0) -> tuple[str, int, bool]:
    kinds = PLACE.findall(line)
    if not kinds:
        out, dangles, _ = _masked(line)
        return re.sub(re.escape(LEFT_OUT) + r"(?: out\])+", LEFT_OUT, out), 0, dangles
    cost = len(line) << min(len(kinds), PARTS)
    if len(kinds) > PARTS or work + cost > WORK:
        return LEFT_OUT, 0, True
    parts = PLACE.split(line)
    shown = tuple("" if kind == PARTED else " " for kind in kinds)
    seen: set[str] = set()
    seen_base: set[str] = set()
    chosen = LEFT_OUT
    dangles = False
    for gaps in itertools.product(("", " "), repeat=len(kinds)):
        joined = parts[0] + "".join(gap + part for gap, part in zip(gaps, parts[1:]))
        reading, d, base = _masked(joined)
        dangles = dangles or d
        seen.add("".join(reading.split()))
        seen_base.add("".join(base.split()))
        if gaps == shown:
            chosen = reading
        if len(seen) > 1 or len(seen_base) > 1:
            return LEFT_OUT, cost, True
    return re.sub(re.escape(LEFT_OUT) + r"(?: out\])+", LEFT_OUT, chosen), cost, dangles


def mask_line(text: str | None, *, max_len: int | None = None) -> str:
    """Mask any single-line or multi-line string into one safe, masked line.

    Masking always runs before optional length truncation.
    """
    if not isinstance(text, str) or not text:
        return ""
    cleaned, _, _ = _read_line(_placed(_marked(text)))
    if max_len is not None and len(cleaned) > max_len:
        if max_len <= len(CUT):
            return cleaned[:max_len]
        return cleaned[: max_len - len(CUT)] + CUT
    return cleaned


def _is_yaml_block(line: str) -> bool:
    if line.startswith("#") or ":" not in line or ("|" not in line and ">" not in line):
        return False
    checks = (line, PLACE.sub("", line), PLACE.sub(" ", line)) if PLACE.search(line) else (line,)
    return any(YAML_BLOCK.search(s) is not None for s in checks)


def _yaml_hidden(lines: list[str]) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    block_indent: int | None = None
    for raw in lines:
        if not (line := _placed(raw)):
            continue
        indent = 0
        for ch in raw:
            if ch.isspace():
                indent += 8 - (indent % 8) if ch == "\t" else 1
            elif ch.isprintable():
                break
        if block_indent is not None and indent <= block_indent:
            block_indent = None
        in_block = block_indent is not None
        if not in_block and _is_yaml_block(line):
            block_indent = indent
        out.append((line, in_block))
    return out


def mask_lines(
    text: str | None,
    *,
    max_lines: int | None = DEFAULT_LINES,
    max_line: int = DEFAULT_LINE_LEN,
    max_total: int | None = DEFAULT_TOTAL_LEN,
    drop_first: bool = False,
    tail_chars: int | None = None,
) -> list[str]:
    """Return bounded, masked last lines after control marking and CR/LF splitting."""
    if not isinstance(text, str) or not text or (max_lines is not None and max_lines <= 0):
        return []
    if tail_chars is not None and tail_chars <= 0:
        return []
    marked = _marked(text)
    if tail_chars is not None and len(marked) > tail_chars:
        marked = marked[-tail_chars:]
        drop_first = True
    lines = BREAK.split(marked)
    if drop_first:
        lines = lines[1:]
    placed = _yaml_hidden(lines)
    if not placed:
        return []
    hide_next = drop_first
    if max_lines is not None and len(placed) > max_lines:
        prev = placed[-max_lines - 1][0]
        hide_next = len(prev) > WORK or _read_line(prev, 0)[2]
        placed = placed[-max_lines:]
    cleaned: list[str] = []
    work = 0
    for line, in_block in placed:
        masked_text, cost, next_dangles = _read_line(line, work)
        work += cost
        cleaned.append(LEFT_OUT if (hide_next or in_block) else masked_text)
        hide_next = next_dangles
    limit = max(0, max_line)
    out = [
        line if len(line) <= limit else (line[: limit - len(CUT)] + CUT if limit > len(CUT) else line[:limit])
        for line in cleaned
    ]
    if max_total is not None:
        while out and sum(len(line) for line in out) > max_total:
            out = out[1:]
    return out


def mask_tail(
    raw: bytes | bytearray | None,
    *,
    max_lines: int = DEFAULT_LINES,
    max_line: int = DEFAULT_LINE_LEN,
    max_total: int = DEFAULT_TOTAL_LEN,
) -> list[str]:
    """Return bounded, masked last lines from the tail of a byte stream.

    If raw is >= TAIL bytes, the first line is dropped whole because it may be
    truncated mid-token or mid-secret-name.
    """
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return []
    return mask_lines(
        bytes(raw[-TAIL:]).decode("utf-8", "replace"),
        max_lines=max_lines,
        max_line=max_line,
        max_total=max_total,
        drop_first=len(raw) >= TAIL,
    )


def roll_tail(kept: bytes, chunk: bytes) -> bytes:
    """Keep at most the last TAIL bytes of a stream."""
    return (bytes(kept) + bytes(chunk))[-TAIL:]
