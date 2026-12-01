"""Zero-I/O structured CLI output unwrapping and token usage parsing.

Supports claude-stream, codex-jsonl, agy-json, and codex-text fallback.
"""
from __future__ import annotations

from collections import namedtuple
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import json
import re
from typing import Any

TAIL = 64 * 1024
BOUND = 10**12
DIGITS = 17
MARKER = "tokens used"
NUMBER = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})*|[0-9]+)\Z")
BREAK = re.compile(r"\r\n|\r|\n")

CODEX_TEXT = "codex-text"
CLAUDE_STREAM = "claude-stream"
CODEX_JSONL = "codex-jsonl"
AGY_JSON = "agy-json"
NAMED = (CLAUDE_STREAM, CODEX_JSONL, AGY_JSON)
FORMS = (CODEX_TEXT,) + NAMED

ORDER = ("input", "cached_input", "cache_read", "cache_write", "output", "thinking", "reasoning", "total")
STATED_AS = {
    CLAUDE_STREAM: (
        ("input", "input_tokens"),
        ("cache_read", "cache_read_input_tokens"),
        ("cache_write", "cache_creation_input_tokens"),
        ("output", "output_tokens"),
    ),
    CODEX_JSONL: (
        ("input", "input_tokens"),
        ("cached_input", "cached_input_tokens"),
        ("cache_write", "cache_write_input_tokens"),
        ("output", "output_tokens"),
        ("reasoning", "reasoning_output_tokens"),
    ),
    AGY_JSON: (
        ("input", "input_tokens"),
        ("cache_read", "cache_read_tokens"),
        ("output", "output_tokens"),
        ("thinking", "thinking_tokens"),
        ("total", "total_tokens"),
    ),
}
PARTS = (("cached_input", "input"), ("thinking", "output"), ("reasoning", "output"))
DEPTH = 64
WORDS = 600
COST_BOUND = 10**12
COST = re.compile(r"[0-9]{1,7}(?:\.[0-9]{1,30})?(?:[eE][+-]?[0-9]{1,2})?\Z")
COST_LENGTH = 40
SURROGATE = re.compile("[\ud800-\udfff]")
TOKEN = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|["{}\[\]]', re.DOTALL)

Unwrapped = namedtuple("Unwrapped", "answer record words why")


class _Literal:
    __slots__ = ("written",)

    def __init__(self, written: str) -> None:
        self.written = written


def none_record(reason: str, form_name: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"not_reported": reason}
    if form_name in FORMS:
        out["form"] = form_name
    return out


def _shallow(text: str) -> bool:
    if text.count("{") + text.count("[") <= DEPTH:
        return True
    depth = 0
    for found in TOKEN.finditer(text):
        tok = found.group()
        if tok == '"':
            return False
        if tok in "{[":
            depth += 1
            if depth > DEPTH:
                return False
        elif tok in "}]":
            depth -= 1
    return True


def _parse_json_object(raw: bytes) -> dict[str, Any]:
    text = bytes(raw).decode("utf-8")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_const(_: str) -> None:
        raise ValueError("invalid JSON constant")

    if not _shallow(text):
        raise ValueError("JSON nested too deep")
    try:
        obj = json.loads(
            text,
            object_pairs_hook=pairs,
            parse_constant=reject_const,
            parse_float=_Literal,
            parse_int=_Literal,
        )
    except RecursionError as exc:
        raise ValueError("JSON nested too deep") from exc
    if not isinstance(obj, dict):
        raise ValueError("expected JSON object")
    return obj


def _count(value: Any) -> int | None:
    if not isinstance(value, _Literal) or not re.fullmatch(r"[0-9]{1,13}", value.written):
        return None
    n = int(value.written)
    return n if n <= BOUND else None


def _cost_micro_usd(value: Any) -> int | None:
    if not isinstance(value, _Literal) or len(value.written) > COST_LENGTH or not COST.match(value.written):
        return None
    try:
        with localcontext() as ctx:
            ctx.prec = 2 * COST_LENGTH
            micro = Decimal(value.written) * 1_000_000
            if not micro.is_finite() or micro < 0 or micro > COST_BOUND:
                return None
            return int(micro.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _counts(source: dict[str, Any], names: tuple[tuple[str, str], ...]) -> tuple[dict[str, int], bool]:
    stated: dict[str, int] = {}
    bad = False
    for kind, key in names:
        if key in source:
            num = _count(source[key])
            if num is None:
                bad = True
            else:
                stated[kind] = num
    return stated, bad


def _parts_valid(stated: dict[str, int]) -> bool:
    return all(part not in stated or whole not in stated or stated[part] <= stated[whole] for part, whole in PARTS)


def _record_of(form_name: str, line: dict[str, Any]) -> dict[str, Any]:
    held = line.get("usage")
    if held is None:
        return none_record("no_figure", form_name)
    if not isinstance(held, dict):
        return none_record("malformed", form_name)
    stated, bad = _counts(held, STATED_AS[form_name])
    if form_name == CLAUDE_STREAM and isinstance(held.get("output_tokens_details"), dict):
        more, worse = _counts(held["output_tokens_details"], (("thinking", "thinking_tokens"),))
        stated.update(more)
        bad = bad or worse
    if bad or not _parts_valid(stated):
        return none_record("malformed", form_name)
    if not stated:
        return none_record("no_figure", form_name)
    record: dict[str, Any] = {"form": form_name, "stated": stated}
    if form_name == CLAUDE_STREAM:
        total_cost = _cost_micro_usd(line.get("total_cost_usd"))
        if total_cost is not None:
            record["stated_cost_micro_usd"] = total_cost
    return record


def _clean_text(text: str) -> str:
    return SURROGATE.sub("\ufffd", text)


def _first_words(*values: Any) -> str | None:
    for val in values:
        if isinstance(val, str) and val.strip():
            return _clean_text(val)[:WORDS]
    return None


def _parse_lines(raw: bytes) -> tuple[list[dict[str, Any]] | None, str | None]:
    items: list[dict[str, Any]] = []
    for line in bytes(raw).split(b"\n"):
        if not line.strip():
            continue
        try:
            items.append(_parse_json_object(line))
        except UnicodeError:
            return None, "no_utf8"
        except ValueError:
            return None, "no_json"
    return items, None


def codex_text_usage(raw: bytes, *, wrapped: bool = False) -> dict[str, Any]:
    """Parse fallback plain-text `codex exec` token total."""
    if not isinstance(raw, (bytes, bytearray)):
        return none_record("no_figure", CODEX_TEXT)
    lines = BREAK.split(bytes(raw[-TAIL:]).decode("utf-8", "replace"))
    if wrapped or len(raw) > TAIL:
        lines = lines[1:]
    hits = [i for i, line in enumerate(lines) if line == MARKER]
    if not hits:
        return none_record("no_figure", CODEX_TEXT)
    after = lines[hits[-1] + 1] if hits[-1] + 1 < len(lines) else ""
    if len(after) > DIGITS or not NUMBER.match(after):
        return none_record("malformed" if after else "no_figure", CODEX_TEXT)
    num = int(after.replace(",", ""))
    if num > BOUND:
        return none_record("malformed", CODEX_TEXT)
    return {"form": CODEX_TEXT, "stated": {"total": num}}


def unwrap(form_name: str | None, raw: bytes) -> Unwrapped:
    """Extract (answer, usage_record, error_words, failure_why) from structured CLI output."""
    if form_name is None:
        text = bytes(raw).decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else ""
        return Unwrapped(_clean_text(text), codex_text_usage(raw), None, None)
    if form_name not in NAMED:
        return Unwrapped(None, none_record("no_form"), None, "no_form")
    nothing = none_record("no_answer_form", form_name)
    if not isinstance(raw, (bytes, bytearray)):
        return Unwrapped(None, nothing, None, "no_json")

    if form_name == AGY_JSON:
        try:
            obj = _parse_json_object(raw)
        except UnicodeError:
            return Unwrapped(None, nothing, None, "no_utf8")
        except ValueError:
            return Unwrapped(None, nothing, None, "no_json")
        record = _record_of(form_name, obj)
        if obj.get("status") != "SUCCESS":
            return Unwrapped(None, record, _first_words(obj.get("error"), obj.get("message")), "not_success")
        if not isinstance(obj.get("response"), str):
            return Unwrapped(None, record, None, "no_answer")
        return Unwrapped(_clean_text(obj["response"]), record, None, None)

    lines, why = _parse_lines(raw)
    if lines is None:
        return Unwrapped(None, nothing, None, why)

    closing = "result" if form_name == CLAUDE_STREAM else "turn.completed"
    at = [i for i, line in enumerate(lines) if line.get("type") == closing]
    failed = [line for line in lines if line.get("type") in ("turn.failed", "error")] if form_name == CODEX_JSONL else []
    said = next(
        (
            w
            for w in (
                _first_words(
                    line.get("message"),
                    line["error"].get("message") if isinstance(line.get("error"), dict) else None,
                )
                for line in failed
            )
            if w
        ),
        None,
    )
    if not at:
        return Unwrapped(None, nothing, said, "not_success" if failed else "no_closing")
    if len(at) > 1 or (form_name == CODEX_JSONL and sum(1 for l in lines if l.get("type") == "turn.started") > 1):
        return Unwrapped(None, nothing, said, "closing_twice")
    if at[0] != len(lines) - 1:
        return Unwrapped(None, nothing, said, "closing_not_last")

    last = lines[-1]
    record = _record_of(form_name, last)
    if form_name == CLAUDE_STREAM:
        if last.get("subtype") != "success" or last.get("is_error") is not False:
            err_words = _first_words(last.get("result")) if last.get("is_error") is True else None
            return Unwrapped(None, record, err_words, "not_success")
        if not isinstance(last.get("result"), str):
            return Unwrapped(None, record, None, "no_answer")
        return Unwrapped(_clean_text(last["result"]), record, None, None)

    if failed:
        return Unwrapped(None, record, said, "not_success")
    before = lines[-2] if len(lines) > 1 else {}
    item = before.get("item") if before.get("type") == "item.completed" else None
    if not isinstance(item, dict) or item.get("type") != "agent_message" or not isinstance(item.get("text"), str):
        return Unwrapped(None, record, None, "no_answer")
    return Unwrapped(_clean_text(item["text"]), record, None, None)


def sum_usage(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate token counts across multiple run records without mixing kinds."""
    kinds: dict[str, int] = {}
    cost_micro = 0
    counted = 0
    cost_counted = 0
    for rec in records:
        if not isinstance(rec, dict) or not isinstance(rec.get("stated"), dict):
            continue
        counted += 1
        for k in ORDER:
            val = rec["stated"].get(k)
            if type(val) is int and val >= 0:
                kinds[k] = kinds.get(k, 0) + val
        c = rec.get("stated_cost_micro_usd")
        if type(c) is int and c >= 0:
            cost_micro += c
            cost_counted += 1
    out: dict[str, Any] = {"runs": len(records), "counted": counted, "kinds": kinds}
    if cost_counted:
        out["stated_cost_micro_usd"] = cost_micro
    return out
