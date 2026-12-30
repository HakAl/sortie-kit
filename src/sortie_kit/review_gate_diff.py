"""Git diff parsing, path classification, and additive-test inspection for --review-when."""
from __future__ import annotations

from dataclasses import dataclass, field
import re

from .review_gate_comments import (
    C_COMMENT_EXTS,
    INNER_BLOCK_COMMENT_RE,
    JS_EXTS,
    blind_comment_views,
    needs_blind_views,
    strip_comments_preserving_offsets,
    translate_java_unicode_escapes,
)

_SPECIAL_MODES = ("120000", "160000")
_INDEX_RE = re.compile(r"^index ([0-9a-f]{7,64})\.\.([0-9a-f]{7,64})(?: [0-7]{6})?\Z")
_HUNK_HDR_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_TEST_CONFIG_RE = re.compile(
    r"(?:^|/)(?:conftest\.py|\.?pytest\.ini|tox\.ini|noxfile\.py|pyproject\.toml|setup\.cfg|package\.json|jest\.config\.[^/]+|vitest\.config\.[^/]+|\.mocharc(?:\.[^/]+)?)\Z",
    re.IGNORECASE,
)
_FIXTURE_OR_SNAPSHOT_RE = re.compile(
    r"(?:^|/)(?:fixtures?|__fixtures__|testdata|__snapshots__)/|(?:^|/)fixtures?\.[^/]+\Z|\.snap\.[^/]+\Z|\.snap\Z",
    re.IGNORECASE,
)
_BROAD_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|specs?)/"
    r"|(?:^|/)test_[^/]+\Z|_tests?\.[^/]+\Z|_specs?\.[^/]+\Z|\.(?:spec|test)\.[^/]+\Z|(?:^|/)tests?\.[^/]+\Z",
    re.IGNORECASE,
)
_TEST_SOURCE_BASENAME_RE = re.compile(
    r"^(?:test_[^/]+|.+_tests?\.[^/]+|.+_specs?\.[^/]+|.+\.(?:spec|test)\.[^/]+|tests?\.[^/]+)\Z",
    re.IGNORECASE,
)
_CAMEL_TEST_RE = re.compile(r"Tests?\.[A-Za-z0-9]+\Z")
_SETUP_TESTS_RE = re.compile(r"^setupTests?\.[A-Za-z0-9]+\Z", re.IGNORECASE)
_TEST_SOURCE_EXTS = frozenset({
    ".py", ".pyi",
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".go", ".rs", ".java", ".kt", ".kts", ".cs",
})

_SKIP_DIRECTIVE_RE = re.compile(
    r"@\s*(?:[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)*(?:skip(?:if|If|Unless)?|xfail|expectedFailure|Ignore|Disabled[A-Za-z0-9_]*)\b"
    r"|@\s*(?:[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)*Test\s*\([^)]*\benabled\s*=\s*false\b"
    r"|\bpytest\s*\.\s*mark\s*\.\s*(?:skip(?:if)?|xfail)\b"
    r"|\bpytest\s*\.\s*(?:skip|xfail|importorskip)\b"
    r"|\bunittest\s*\.\s*(?:skip(?:If|Unless)?|expectedFailure|SkipTest)\b"
    r"|\b(?:__unittest_skip__|__unittest_skip_why__|__unittest_expecting_failure__|SkipTest)\b"
    r"|\bskipTest\s*\("
    r"|\b__test__\s*="
    r"|\bcollect_ignore(?:_glob)?\b"
    r"|\b[A-Za-z_][A-Za-z0-9_]*\s*\.\s*Skip(?:f|Now)?\b"
    r"|(?:\.\s*(?:skip(?:If)?|only|todo|fixme|failing)(?:\s*\.\s*each)?|\b(?:xit|xdescribe|xtest|fit|fdescribe))\s*\("
    r"|#\[\s*ignore\b"
    r"|\[\s*(?:[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)*Ignore\b"
    r"|\b(?:Fact|Theory)\s*\([^)]*\bSkip\s*="
)
_JS_SKIP_RE = re.compile(
    r"\.\s*(?:skip(?:If)?|only|todo|fixme|failing)\b"
    r"""|(?:\b(?:skip|todo|only)|["'`](?:skip|todo|only)["'`]|\[[\s"'`]*(?:skip|todo|only)[\s"'`]*\])\s*:"""
)
_GO_SKIP_RE = re.compile(r"^\s*//\s*(?:go:build|\+build)\b|\.\s*Skip(?:f|Now)?\b", re.MULTILINE)
_RS_SKIP_RE = re.compile(r"#\[\s*(?:ignore|cfg)\b")
_CS_HSPACE = r"(?:[^\S\n\r\u0085\u2028\u2029]|\ufeff)*"
_CS_SKIP_RE = re.compile(
    rf"\bSkip\s*=|(?:^|[\r\u0085\u2028\u2029]){_CS_HSPACE}#{_CS_HSPACE}if\b",
    re.MULTILINE,
)
_JVM_SKIP_RE = re.compile(r"\benabled\s*=\s*false\b")
_EXT_SKIP_MAP: dict[str, re.Pattern[str]] = {
    **{e: _JS_SKIP_RE for e in JS_EXTS},
    ".go": _GO_SKIP_RE, ".rs": _RS_SKIP_RE, ".cs": _CS_SKIP_RE,
    ".java": _JVM_SKIP_RE, ".kt": _JVM_SKIP_RE, ".kts": _JVM_SKIP_RE,
}

_C_SIMPLE_ESCAPES = {
    ord("a"): 7, ord("b"): 8, ord("f"): 12, ord("n"): 10,
    ord("r"): 13, ord("t"): 9, ord("v"): 11, ord("\\"): 92, ord('"'): 34,
}


def is_test_config_path(path: str) -> bool:
    return bool(_TEST_CONFIG_RE.search(path))


def is_fixture_or_snapshot_path(path: str) -> bool:
    return bool(_FIXTURE_OR_SNAPSHOT_RE.search(path))


def _path_ext(path: str) -> str:
    base = path.rsplit("/", 1)[-1]
    dot = base.rfind(".")
    return base[dot:].lower() if dot > 0 else ""


def is_test_source_path(path: str) -> bool:
    """True for recognized test-file basenames in covered languages (excluding configs, helpers, setup, fixtures)."""
    if is_test_config_path(path) or is_fixture_or_snapshot_path(path):
        return False
    base = path.rsplit("/", 1)[-1]
    if _SETUP_TESTS_RE.fullmatch(base):
        return False
    if not (_TEST_SOURCE_BASENAME_RE.fullmatch(base) or _CAMEL_TEST_RE.search(base)):
        return False
    return _path_ext(path) in _TEST_SOURCE_EXTS


def is_test_or_fixture_path(path: str) -> bool:
    if is_test_config_path(path) or is_fixture_or_snapshot_path(path) or _BROAD_TEST_PATH_RE.search(path):
        return True
    base = path.rsplit("/", 1)[-1]
    return bool(_CAMEL_TEST_RE.search(base))


def _patterns_for_ext(ext: str) -> tuple[re.Pattern[str], ...]:
    extra = _EXT_SKIP_MAP.get(ext)
    return (_SKIP_DIRECTIVE_RE, extra) if extra is not None else (_SKIP_DIRECTIVE_RE,)


def _span_overlaps(s: int, e: int, spans: list[tuple[int, int]]) -> bool:
    return s < e and any(s < ae and a_s < e for a_s, ae in spans)


def _check_hunk_text(
    text: str,
    ext: str,
    pats: tuple[re.Pattern[str], ...],
    added_spans: list[tuple[int, int]],
    ctx_spans: list[tuple[int, int]],
    *,
    ctx_has_backtick: bool,
    orig_spans: list[tuple[int, int]] | None = None,
) -> bool:
    def _orig(s: int, e: int) -> tuple[int, int]:
        if orig_spans is None or s >= e:
            return s, e
        return orig_spans[s][0], orig_spans[e - 1][1]

    if any(_span_overlaps(*_orig(m.start(), m.end()), added_spans) for p in pats for m in p.finditer(text)):
        return True
    cleaned, unmatched, blocks = strip_comments_preserving_offsets(text, ext)
    if ext in JS_EXTS and ctx_has_backtick:
        _, u2, b2 = strip_comments_preserving_offsets(text, ext, allow_backtick=False)
        unmatched.extend(u2)
        blocks.extend(b2)
    if ext in C_COMMENT_EXTS and "/*" in text:
        blocks.extend((m.start(), m.end()) for m in INNER_BLOCK_COMMENT_RE.finditer(text))
    if any(_span_overlaps(*_orig(bs, be), added_spans) for bs, be in unmatched):
        return True
    if any(
        (_span_overlaps(*_orig(bs, bs + 2), added_spans) or _span_overlaps(*_orig(be - 2, be), added_spans))
        and _span_overlaps(*_orig(bs, be), ctx_spans)
        for bs, be in blocks
    ):
        return True
    views = [cleaned] if cleaned != text else []
    if needs_blind_views(text, ext):
        views.extend(v for v in blind_comment_views(text, ext) if v != text and v not in views)
    return any(
        _span_overlaps(*_orig(m.start(), m.end()), added_spans)
        for view in views for p in pats for m in p.finditer(view)
    )


def has_test_skip_directive(line: str, *, path: str = "") -> bool:
    ext = _path_ext(path)
    pats = _patterns_for_ext(ext)
    spans = [(0, len(line))]
    if _check_hunk_text(line, ext, pats, spans, [], ctx_has_backtick=False):
        return True
    if ext == ".java" and "\\u" in line:
        j_text, j_spans = translate_java_unicode_escapes(line)
        if j_text != line and _check_hunk_text(
            j_text, ext, pats, spans, [], ctx_has_backtick=False, orig_spans=j_spans
        ):
            return True
    return False


def _unquote_git_path(raw_path: bytes) -> str | None:
    if not raw_path:
        return None
    if raw_path.startswith(b'"'):
        if len(raw_path) < 2 or not raw_path.endswith(b'"'):
            return None
        inner = raw_path[1:-1]
        out = bytearray()
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch != 92:
                out.append(ch)
                i += 1
                continue
            i += 1
            if i >= len(inner):
                return None
            esc = inner[i]
            if esc in _C_SIMPLE_ESCAPES:
                out.append(_C_SIMPLE_ESCAPES[esc])
                i += 1
            elif 48 <= esc <= 55:
                if i + 3 > len(inner):
                    return None
                oct_b = inner[i:i + 3]
                if not all(48 <= b <= 55 for b in oct_b):
                    return None
                val = int(oct_b.decode("ascii"), 8)
                if val > 255:
                    return None
                out.append(val)
                i += 3
            else:
                return None
        raw_bytes = bytes(out)
    else:
        raw_bytes = raw_path
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _parse_header_path(raw: bytes, prefix: str) -> tuple[str | None, bool]:
    """Return (path_or_none, ok). ok is True for /dev/null or valid prefixed path."""
    if raw.endswith(b"\t"):
        raw = raw[:-1]
    decoded = _unquote_git_path(raw)
    if decoded is None:
        return None, False
    if decoded == "/dev/null":
        return None, True
    if not decoded.startswith(prefix):
        return None, False
    return decoded[len(prefix):], True


@dataclass
class PatchSection:
    old_path: str | None = None
    new_path: str | None = None
    saw_old_path: bool = False
    saw_new_path: bool = False
    index_oids: tuple[str, str] | None = None
    added_lines: list[str] = field(default_factory=list)
    hunks: list[list[tuple[str, str]]] = field(default_factory=list)
    deleted_count: int = 0
    saw_hunk: bool = False
    is_binary: bool = False
    invalid: bool = False


def _parse_hunk_header(raw_line: bytes) -> tuple[int, int] | None:
    try:
        hdr = raw_line.decode("utf-8")
    except UnicodeDecodeError:
        return None
    m = _HUNK_HDR_RE.match(hdr)
    if m is None:
        return None
    old_n = 1 if m.group(2) is None else int(m.group(2))
    new_n = 1 if m.group(4) is None else int(m.group(4))
    return old_n, new_n


def parse_patch_sections(patch_data: bytes) -> dict[str, PatchSection] | None:
    """Parse unified git diff strictly by splitting on b'\\n'; return None if framing is invalid."""
    if not patch_data:
        return {}
    lines = patch_data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    sections: list[PatchSection] = []
    cur: PatchSection | None = None
    in_hunk = False
    cur_hunk: list[tuple[str, str]] | None = None
    hunk_expected: tuple[int, int] | None = None
    hunk_old = hunk_new = 0

    def _close_hunk() -> None:
        nonlocal cur_hunk, hunk_expected, hunk_old, hunk_new
        if cur is not None and hunk_expected is not None:
            if hunk_old != hunk_expected[0] or hunk_new != hunk_expected[1]:
                cur.invalid = True
        cur_hunk = None
        hunk_expected = None
        hunk_old = hunk_new = 0

    for raw_line in lines:
        if raw_line.startswith(b"diff --git "):
            _close_hunk()
            cur = PatchSection()
            sections.append(cur)
            in_hunk = False
            continue
        if cur is None:
            return None
        if cur.is_binary:
            continue
        if raw_line.startswith(b"@@ "):
            _close_hunk()
            counts = _parse_hunk_header(raw_line)
            if counts is None:
                cur.invalid = True
                continue
            cur.saw_hunk = True
            in_hunk = True
            hunk_expected = counts
            hunk_old = hunk_new = 0
            cur_hunk = []
            cur.hunks.append(cur_hunk)
            continue
        if not in_hunk:
            if raw_line == b"GIT binary patch" or raw_line.startswith(b"Binary files "):
                cur.is_binary = True
                continue
            if raw_line.startswith(b"index "):
                if cur.index_oids is not None:
                    cur.invalid = True
                    continue
                try:
                    m = _INDEX_RE.fullmatch(raw_line.decode("ascii"))
                except UnicodeDecodeError:
                    m = None
                if m is None:
                    cur.invalid = True
                else:
                    cur.index_oids = (m.group(1), m.group(2))
                continue
            if raw_line.startswith(b"--- "):
                if cur.saw_old_path:
                    cur.invalid = True
                    continue
                cur.saw_old_path = True
                p_val, ok = _parse_header_path(raw_line[4:], "a/")
                if not ok:
                    cur.invalid = True
                cur.old_path = p_val
                continue
            if raw_line.startswith(b"+++ "):
                if cur.saw_new_path:
                    cur.invalid = True
                    continue
                cur.saw_new_path = True
                p_val, ok = _parse_header_path(raw_line[4:], "b/")
                if not ok:
                    cur.invalid = True
                cur.new_path = p_val
                continue
            continue
        if raw_line.startswith(b"+"):
            hunk_new += 1
            try:
                text = raw_line[1:].decode("utf-8")
                cur.added_lines.append(text)
                if cur_hunk is not None:
                    cur_hunk.append(("+", text))
            except UnicodeDecodeError:
                cur.invalid = True
        elif raw_line.startswith(b"-"):
            hunk_old += 1
            cur.deleted_count += 1
        elif raw_line.startswith(b" "):
            hunk_old += 1
            hunk_new += 1
            try:
                text = raw_line[1:].decode("utf-8")
                if cur_hunk is not None:
                    cur_hunk.append((" ", text))
            except UnicodeDecodeError:
                cur.invalid = True
        elif raw_line == b"\\ No newline at end of file":
            continue
        else:
            cur.invalid = True

    _close_hunk()
    by_path: dict[str, PatchSection] = {}
    ambiguous: set[str] = set()
    for sec in sections:
        key = sec.new_path or sec.old_path
        if key is None:
            continue
        if key in by_path:
            ambiguous.add(key)
        else:
            by_path[key] = sec
    for key in ambiguous:
        by_path[key].invalid = True
    return by_path


def _hunk_introduces_skip_directive(hunk: list[tuple[str, str]], ext: str) -> bool:
    """Check added lines and any multi-line or comment-interleaved directive overlapping added tokens."""
    pats = _patterns_for_ext(ext)
    parts: list[str] = []
    added_spans: list[tuple[int, int]] = []
    ctx_spans: list[tuple[int, int]] = []
    pos = 0
    for kind, text in hunk:
        if parts:
            pos += 1
        parts.append(text)
        end = pos + len(text)
        if kind == "+":
            if any(p.search(text) for p in pats):
                return True
            added_spans.append((pos, end))
        else:
            ctx_spans.append((pos, end))
        pos = end
    if not added_spans:
        return False
    joined = "\n".join(parts)
    ctx_bt = ext in JS_EXTS and any(k == " " and "`" in t for k, t in hunk)
    if _check_hunk_text(joined, ext, pats, added_spans, ctx_spans, ctx_has_backtick=ctx_bt):
        return True
    if ext == ".java" and "\\u" in joined:
        j_text, j_spans = translate_java_unicode_escapes(joined)
        if j_text != joined and _check_hunk_text(
            j_text, ext, pats, added_spans, ctx_spans, ctx_has_backtick=False, orig_spans=j_spans
        ):
            return True
    return False


def is_purely_additive_test_source_edit(
    *,
    path: str,
    old_m: str,
    new_m: str,
    old_oid: str,
    new_oid: str,
    added: int | None,
    deleted: int | None,
    patch_sections: dict[str, PatchSection] | None,
    patch_truncated: bool,
) -> bool:
    """True only when a modified test source file is verified purely additive with no skip/disable directives."""
    if not is_test_source_path(path):
        return False
    if added is None or deleted is None or deleted != 0 or added <= 0:
        return False
    if old_m != new_m or old_m in _SPECIAL_MODES or new_m in _SPECIAL_MODES:
        return False
    if patch_truncated or patch_sections is None:
        return False
    sec = patch_sections.get(path)
    if sec is None or sec.invalid or sec.is_binary or not sec.saw_hunk:
        return False
    if sec.old_path != path or sec.new_path != path:
        return False
    if sec.index_oids is None:
        return False
    short_old, short_new = sec.index_oids
    if not (old_oid.startswith(short_old) and new_oid.startswith(short_new)):
        return False
    if sec.deleted_count != 0 or len(sec.added_lines) != added:
        return False
    ext = _path_ext(path)
    return not any(_hunk_introduces_skip_directive(hunk, ext) for hunk in sec.hunks)
