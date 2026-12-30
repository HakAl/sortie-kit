"""Offset-preserving comment and lexical helpers for --review-when additive-test checks."""
from __future__ import annotations

import re

JS_EXTS = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})
C_COMMENT_EXTS = JS_EXTS | frozenset({".go", ".rs", ".java", ".kt", ".kts", ".cs"})
PY_EXTS = frozenset({".py", ".pyi"})

_JS_LINE_BREAKS = "\n\r\u2028\u2029"
_CS_LINE_BREAKS = "\n\r\u0085\u2028\u2029"
_JVM_LINE_BREAKS = "\n\r"
_LF_LINE_BREAKS = "\n"

INNER_BLOCK_COMMENT_RE = re.compile(r"/\*(?:(?!/\*)[\s\S])*?\*/")
_BLIND_LINE_RE_JS = re.compile(r"//[^\n\r\u2028\u2029]*")
_BLIND_LINE_RE_CS = re.compile(r"//[^\n\r\u0085\u2028\u2029]*")
_BLIND_LINE_RE_JVM = re.compile(r"//[^\n\r]*")
_BLIND_LINE_RE_LF = re.compile(r"//[^\n]*")
_JS_HTML_COMMENT_RE = re.compile(r"(?:<!--|-->)[^\n\r\u2028\u2029]*")
_JS_REGEX_PREV_PUNCT = frozenset("(,=[!&|?:;{*%^~<>")
_JS_REGEX_PREV_KEYWORDS = frozenset({
    "return", "throw", "case", "in", "typeof", "void",
    "delete", "new", "else", "do",
})
_JS_REGEX_FLAGS = frozenset("dgimsuvy")
_IDENT_CONT = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_HSPACE = " \t\f\v\ufeff"


def translate_java_unicode_escapes(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Translate JLS 3.3 Unicode escapes while recording each output char's original (start, end) span."""
    out: list[str] = []
    spans: list[tuple[int, int]] = []
    i, n = 0, len(text)
    backslashes = 0
    prev_was_escape = False
    while i < n:
        ch = text[i]
        if ch == "\\" and (prev_was_escape or backslashes % 2 == 0) and i + 1 < n and text[i + 1] == "u":
            j = i + 1
            while j < n and text[j] == "u":
                j += 1
            if j + 4 <= n and all(c in _HEX_DIGITS for c in text[j:j + 4]):
                ch_out = chr(int(text[j:j + 4], 16))
                out.append(ch_out)
                spans.append((i, j + 4))
                i = j + 4
                backslashes = backslashes + 1 if ch_out == "\\" else 0
                prev_was_escape = True
                continue
        out.append(ch)
        spans.append((i, i + 1))
        backslashes = backslashes + 1 if ch == "\\" else 0
        prev_was_escape = False
        i += 1
    return "".join(out), spans


def _line_breaks_for_ext(ext: str) -> tuple[str, re.Pattern[str]]:
    if ext in JS_EXTS:
        return _JS_LINE_BREAKS, _BLIND_LINE_RE_JS
    if ext == ".cs":
        return _CS_LINE_BREAKS, _BLIND_LINE_RE_CS
    if ext in (".java", ".kt", ".kts") or ext in PY_EXTS:
        return _JVM_LINE_BREAKS, _BLIND_LINE_RE_JVM
    return _LF_LINE_BREAKS, _BLIND_LINE_RE_LF


def needs_blind_views(text: str, ext: str) -> bool:
    if ext not in C_COMMENT_EXTS:
        return False
    if "/*" in text or "//" in text:
        return True
    return ext in JS_EXTS and ("\ufeff" in text or "<!--" in text or "-->" in text)


def blind_comment_views(text: str, ext: str) -> tuple[str, ...]:
    """Quote-blind comment-stripped views preserving exact offsets and per-language line breaks."""
    breaks, line_re = _line_breaks_for_ext(ext)

    def _spaces(m: re.Match[str]) -> str:
        return "".join(ch if ch in breaks else " " for ch in m.group(0))

    base = text.replace("\ufeff", " ") if ext in JS_EXTS and "\ufeff" in text else text
    b = INNER_BLOCK_COMMENT_RE.sub(_spaces, base)
    bl = line_re.sub(_spaces, b)
    if ext in JS_EXTS and ("<!--" in bl or "-->" in bl):
        return b, bl, _JS_HTML_COMMENT_RE.sub(_spaces, bl)
    return b, bl


def _can_start_js_regex(out: list[str]) -> bool:
    """True when the token immediately preceding '/' in comment-stripped output allows a JS regex literal."""
    k = len(out) - 1
    while k >= 0 and out[k] in _HSPACE:
        k -= 1
    if k < 0:
        return False
    ch = out[k]
    if ch in _JS_REGEX_PREV_PUNCT:
        return True
    if ch in "+-":
        return not (k > 0 and out[k - 1] == ch)
    if ch in _IDENT_CONT:
        w = k
        while w > 0 and out[w - 1] in _IDENT_CONT:
            w -= 1
        p = w - 1
        while p >= 0 and out[p] in _HSPACE:
            p -= 1
        if p >= 0 and out[p] == ".":
            return False
        return "".join(out[w:k + 1]) in _JS_REGEX_PREV_KEYWORDS
    return False


def _scan_js_regex_end(text: str, i: int, out: list[str]) -> int | None:
    """If text[i] == '/' begins a clear single-line JS regex literal, return end offset after flags."""
    if not _can_start_js_regex(out):
        return None
    n = len(text)
    j = i + 1
    if j >= n or text[j] in ("/", "*") or text[j] in _JS_LINE_BREAKS:
        return None
    in_class = False
    while j < n:
        c = text[j]
        if c in _JS_LINE_BREAKS:
            return None
        if c == "\\":
            if j + 1 >= n or text[j + 1] in _JS_LINE_BREAKS:
                return None
            j += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
            j += 1
            continue
        if c == "[":
            in_class = True
            j += 1
            continue
        if c == "/":
            if j + 1 < n and text[j + 1] == "*":
                return None
            j += 1
            while j < n and text[j] in _JS_REGEX_FLAGS:
                j += 1
            return j
        j += 1
    return None


def strip_comments_preserving_offsets(
    text: str, ext: str, *, allow_backtick: bool = True
) -> tuple[str, list[tuple[int, int]], list[tuple[int, int]]]:
    """Replace comments outside strings/regexes with spaces (preserving offsets); return (cleaned, unmatched, blocks)."""
    if ext not in C_COMMENT_EXTS and ext not in PY_EXTS:
        return text, [], []
    is_py = ext in PY_EXTS
    is_js = ext in JS_EXTS
    breaks, _ = _line_breaks_for_ext(ext)
    out: list[str] = []
    unmatched: list[tuple[int, int]] = []
    blocks: list[tuple[int, int]] = []
    quote: str | None = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote or (quote in ("'", '"') and ch in "\n\r"):
                quote = None
            i += 1
            continue
        if is_js and ch == "\ufeff":
            out.append(" ")
            i += 1
            continue
        if is_py and ch == "#":
            while i < n and text[i] not in breaks:
                out.append(" ")
                i += 1
            continue
        if not is_py and ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                while i < n and text[i] not in breaks:
                    out.append(" ")
                    i += 1
                continue
            if nxt == "*":
                end = text.find("*/", i + 2)
                if end < 0:
                    unmatched.append((i, n))
                    while i < n:
                        out.append(text[i] if text[i] in breaks else " ")
                        i += 1
                else:
                    stop = end + 2
                    blocks.append((i, stop))
                    while i < stop:
                        out.append(text[i] if text[i] in breaks else " ")
                        i += 1
                continue
            if is_js:
                re_end = _scan_js_regex_end(text, i, out)
                if re_end is not None:
                    out.extend(text[i:re_end])
                    i = re_end
                    continue
        if not is_py and ch == "*" and i + 1 < n and text[i + 1] == "/":
            unmatched.append((i, i + 2))
            out.append(" ")
            out.append(" ")
            i += 2
            continue
        if ch in ("'", '"') or (allow_backtick and not is_py and ch == "`"):
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out), unmatched, blocks
