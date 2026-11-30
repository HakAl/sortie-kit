"""What a seat's CLI stated of the tokens it used, as the host read it from the pipe.

Nothing here measures anything. A figure is a statement of the process a seat ran,
on a pipe that the seat's own work also reaches, and is kept as that: "as the CLI
reported it". A figure that is missing, malformed or out of bounds is not reported,
with a reason from a fixed list, and never 0. No I/O in this module.

Four forms are known. One is derived from a kept seat's arguments: the text form of
`codex exec`, which ends its transcript with a line `tokens used` and a line with one
number. Three are named by a seat that is signed to print them, and for those this is
also the one place that takes the seat's ANSWER out of what its CLI printed (`unwrap`):
`claude-stream` (lines of JSON that end with one `result` line), `codex-jsonl` (lines
of JSON that end with one `turn.completed` line) and `agy-json` (one JSON object).
"""
from collections import namedtuple
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import json
import re

TAIL = 64 * 1024  # bytes of the end of a pipe that are looked through for a figure of the text form
END = 1024 * 1024  # bytes of the end of a pipe that are kept for the closing line of a form
BOUND = 10 ** 12  # the largest count that is taken for one
DIGITS = 17  # characters of the number line: checked before the number is made
MARKER = "tokens used"
NUMBER = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})*|[0-9]+)\Z")
BREAK = re.compile(r"\r\n|\r|\n")
CODEX_TEXT = "codex-text"
CLAUDE_STREAM, CODEX_JSONL, AGY_JSON = "claude-stream", "codex-jsonl", "agy-json"
NAMED = (CLAUDE_STREAM, CODEX_JSONL, AGY_JSON)  # the forms a profile names and a seat is signed with
FORMS = (CODEX_TEXT,) + NAMED
# The kinds of tokens each form states, under the host's names, and where its CLI states each.
KINDS = {
    CODEX_TEXT: ("total",),
    CLAUDE_STREAM: ("input", "cache_read", "cache_write", "output", "thinking"),
    CODEX_JSONL: ("input", "cached_input", "cache_write", "output", "reasoning"),
    AGY_JSON: ("input", "cache_read", "output", "thinking", "total"),
}
ORDER = ("input", "cached_input", "cache_read", "cache_write", "output", "thinking", "reasoning", "total")
STATED_AS = {
    CLAUDE_STREAM: (("input", "input_tokens"), ("cache_read", "cache_read_input_tokens"),
                    ("cache_write", "cache_creation_input_tokens"), ("output", "output_tokens")),
    CODEX_JSONL: (("input", "input_tokens"), ("cached_input", "cached_input_tokens"),
                  ("cache_write", "cache_write_input_tokens"), ("output", "output_tokens"),
                  ("reasoning", "reasoning_output_tokens")),
    AGY_JSON: (("input", "input_tokens"), ("cache_read", "cache_read_tokens"), ("output", "output_tokens"),
               ("thinking", "thinking_tokens"), ("total", "total_tokens")),
}
MODEL_ROW = (("input", "inputTokens"), ("cache_read", "cacheReadInputTokens"),
             ("cache_write", "cacheCreationInputTokens"), ("output", "outputTokens"), ("thinking", "thinkingTokens"))
# A kind that its CLI counts inside another: a record in which the part is above its whole is malformed.
PARTS = (("cached_input", "input"), ("thinking", "output"), ("reasoning", "output"))
DEPTH = 64  # levels of nesting a line may have; checked before the line is parsed
WORDS = 600  # characters of the words a form itself gives for a run that failed
COST_BOUND = 10 ** 12  # micro-dollars: the largest cost that is taken for one, a million dollars
COST = re.compile(r"[0-9]{1,7}(?:\.[0-9]{1,30})?(?:[eE][+-]?[0-9]{1,2})?\Z")
COST_LENGTH = 40  # characters of a cost as it is written: checked before a number is made of it
MODELS = 8  # rows by model that one record keeps
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}\Z")  # as grants.MODEL
BASIS = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
SURROGATE = re.compile("[\ud800-\udfff]")
# One pass over a line: a whole string, or one character that opens or closes, or a quote that opens a
# string which never closes. The first alternative fails once at most, so the pass is linear.
TOKEN = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|["{}\[\]]', re.DOTALL)
# Why a run has no figure. The state keeps the word, the report says the sentence.
REASONS = {
    "no_form": "the host has no reader of usage for the form the seat runs its CLI in",
    "not_ended": "the process did not end on its own with status 0",
    "no_end": "the end of what it printed was not seen",
    "no_figure": "no figure in what it printed",
    "malformed": "the figure is malformed or out of bounds",
    "not_recorded": "the host that ran it recorded none",
    "no_log": "the kept log is not there, is not what the host kept or could not be read",
    "no_answer_form": "what it printed is not in the form its seat is signed to print",
    "too_large": "it printed more than the host holds",
}
# Why what a seat printed gave no answer, for the reason of a failed review attempt.
WHYS = {
    "no_form": "the seat is signed for no form the host unwraps",
    "no_utf8": "a line of it is no UTF-8 text",
    "no_json": "a line of it is no JSON object the host reads",
    "no_closing": "it has no closing line of the CLI",
    "closing_twice": "it has more than one closing line or more than one turn",
    "closing_not_last": "its closing line is not its last line",
    "not_success": "its CLI says the run did not succeed",
    "no_answer": "it ends with no answer where the form has one",
}
Unwrapped = namedtuple("Unwrapped", "answer record words why")


def form(seat):
    """The form a signed seat states usage in, from the seat object of the grant alone,
    or None. It decides which reader runs and nothing else."""
    if not isinstance(seat, dict):
        return None
    if "output" in seat:
        # What the seat is signed to print. A seat with a key that names none of the forms has none.
        named = seat["output"]
        return named if isinstance(named, str) and named in NAMED else None
    # A seat with no such key, as every seat of a grant of format 4 is: only the built-in codex
    # profile's text form states a figure, and a profile of the user's own cannot have that name.
    if seat.get("agent") != "codex":
        return None
    argv = seat.get("argv")
    if not isinstance(argv, list) or not argv or argv[0] != "exec" or "--json" in argv:
        return None
    return CODEX_TEXT


def roll(held, chunk):
    """The rolling end of a pipe for the readers here: `(bytes, wrapped)`, at most TAIL
    bytes, `wrapped` once anything was let go at the front."""
    kept, wrapped = held if held is not None else (b"", False)
    joined = bytes(kept) + bytes(chunk)
    return joined[-TAIL:], wrapped or len(joined) > TAIL


def none(reason, named=None):
    """A record that says no figure is reported, and why."""
    record = {"not_reported": reason if reason in REASONS else "malformed"}
    if named in FORMS:
        record["form"] = named
    return record


def codex_text(raw, wrapped=False):
    """The one total of the text form. The LAST line that is exactly the marker decides:
    the line after it is the number or nothing is reported. An earlier pair, which a
    transcript can hold from a file the run read, is never taken in its place."""
    if not isinstance(raw, (bytes, bytearray)):
        return none("no_figure", CODEX_TEXT)
    lines = BREAK.split(bytes(raw[-TAIL:]).decode("utf-8", "replace"))
    if wrapped or len(raw) > TAIL:
        lines = lines[1:]  # the first may be the end of a line whose beginning was let go
    at = [i for i, line in enumerate(lines) if line == MARKER]
    if not at:
        return none("no_figure", CODEX_TEXT)
    after = lines[at[-1] + 1] if at[-1] + 1 < len(lines) else ""
    if len(after) > DIGITS or not NUMBER.match(after):
        return none("malformed" if after else "no_figure", CODEX_TEXT)
    count = int(after.replace(",", ""))
    if count > BOUND:
        return none("malformed", CODEX_TEXT)
    return {"form": CODEX_TEXT, "stated": {"total": count}}


def read(named, end, *, ended, whole):
    """The record of one run. `named` is the seat's form, `end` the `roll` of the pipe
    the form's figure stands on, `ended` whether the host saw the process end on its
    own with status 0, `whole` whether that pipe gave its end. A run that did not
    finish has no figure of its own, whatever its transcript holds."""
    if named != CODEX_TEXT:
        return none("no_form")
    if not ended:
        return none("not_ended", named)
    if not whole:
        return none("no_end", named)
    raw, wrapped = end if end is not None else (b"", False)
    return codex_text(raw, wrapped)


def of_run(named, record, *, ended, whole):
    """The record of one run of a seat with a named form: `record` as `unwrap` or `tail`
    gave it, under the same two conditions as `read`."""
    if named not in NAMED:
        return none("no_form")
    if not ended:
        return none("not_ended", named)
    if not whole:
        return none("no_end", named)
    if record is None:
        return none("no_figure", named)
    if checked(record) is None or record.get("form") != named:
        return none("malformed", named)
    return record


class Literal:
    """A number of a parsed line, kept as it was written. No number is made of it by the
    parser; `count` and `cost` make one where the host reads one, after their own checks."""
    __slots__ = ("written",)

    def __init__(self, written):
        self.written = written


def shallow(text):
    """Whether a line nests at most DEPTH levels, strings left out. A line with no more
    than DEPTH characters that open cannot nest deeper and is not walked."""
    if text.count("{") + text.count("[") <= DEPTH:
        return True
    depth = 0
    for found in TOKEN.finditer(text):
        token = found.group()
        if token == '"':
            return False  # a string that does not close: no JSON, and nothing after it is read
        if token in "{[":
            depth += 1
            if depth > DEPTH:
                return False
        elif token in "}]":
            depth -= 1
    return True


def parsed(raw):
    """One JSON object from bytes, under the rules for everything a CLI printed: strict
    UTF-8, bounded nesting, no key twice, no constant that is no JSON, and every number
    kept as a `Literal`. Raises UnicodeError for the first and ValueError for the rest."""
    text = bytes(raw).decode("utf-8")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("a key twice")
            result[key] = value
        return result

    def refused(_):
        raise ValueError("no JSON constant")

    if not shallow(text):
        raise ValueError("nested too deep")
    try:
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=refused, parse_float=Literal,
                           parse_int=Literal)
    except RecursionError as exc:
        raise ValueError("nested too deep") from exc
    if not isinstance(value, dict):
        raise ValueError("no object")
    return value


def count(value):
    """A count of tokens from a literal, or None: digits alone, at most 13, at most BOUND."""
    if not isinstance(value, Literal) or not re.fullmatch("[0-9]{1,13}", value.written):
        return None
    number = int(value.written)
    return number if number <= BOUND else None


def cost(value):
    """Whole micro-dollars from a cost in dollars as it was written, or None. Made by
    `Decimal` of the literal and rounded half to even; never a binary float."""
    if not isinstance(value, Literal) or len(value.written) > COST_LENGTH or not COST.match(value.written):
        return None
    try:
        micro = Decimal(value.written) * 1_000_000
        if not micro.is_finite() or micro < 0 or micro > COST_BOUND:
            return None
        return int(micro.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def counts(source, names):
    """`(stated, bad)` of the kinds `names` gives as (kind, key) that `source` holds: a key
    that is there with anything but a count in bounds is `bad`."""
    stated, bad = {}, False
    for kind, key in names:
        if key in source:
            number = count(source[key])
            if number is None:
                bad = True
            else:
                stated[kind] = number
    return stated, bad


def apart(stated):
    """False where a part is above its whole."""
    return all(part not in stated or whole not in stated or stated[part] <= stated[whole] for part, whole in PARTS)


def record_of(named, line):
    """What a form's closing line, or agy's one object, states of the run's tokens: the
    record. An envelope that is sound and states none, or states them in another shape,
    has a record that says so; that is never a reason against its answer."""
    held = line.get("usage")
    if held is None:
        return none("no_figure", named)
    if not isinstance(held, dict):
        return none("malformed", named)
    stated, bad = counts(held, STATED_AS[named])
    if named == CLAUDE_STREAM and isinstance(held.get("output_tokens_details"), dict):
        more, worse = counts(held["output_tokens_details"], (("thinking", "thinking_tokens"),))
        stated.update(more)
        bad = bad or worse
    if bad or not apart(stated):
        return none("malformed", named)
    if not stated:
        return none("no_figure", named)
    record = {"form": named, "stated": stated}
    if named == CLAUDE_STREAM:
        record.update(stated_cost(line))
    return record


def stated_cost(line):
    """The cost the claude CLI itself states and its rows by model, as keys for a record.
    A cost that is malformed costs the cost alone. Rows that cannot all be kept (no
    object, more than MODELS, a name that is no model name, counts that are no counts)
    cost the rows and the cost: a cost whose basis cannot be said is not shown as one."""
    out, total = {}, cost(line.get("total_cost_usd"))
    rows = line.get("modelUsage")
    if rows is None:
        return out if total is None else {"stated_cost_micro_usd": total}
    if not isinstance(rows, dict) or len(rows) > MODELS:
        return out
    models = []
    for name, row in rows.items():
        if not isinstance(name, str) or not MODEL.match(name) or not isinstance(row, dict):
            return out
        stated, bad = counts(row, MODEL_ROW)
        if bad or not stated or not apart(stated):
            return out
        kept = {"model": name, "stated": stated}
        own = cost(row.get("costUSD"))
        if own is not None:
            kept["stated_cost_micro_usd"] = own
        basis = row.get("costBasis")
        if isinstance(basis, str) and BASIS.match(basis):
            kept["cost_basis"] = basis
        models.append(kept)
    if total is not None:
        out["stated_cost_micro_usd"] = total
    if models:
        out["models"] = models
        said = {row.get("cost_basis") for row in models}
        if len(said) == 1 and None not in said:
            out["cost_basis"] = said.pop()
    return out


def clean(text):
    """Text from a parsed line as it can be written anywhere: a lone surrogate, which an
    escape in JSON can make and UTF-8 cannot hold, becomes the replacement character, as
    a byte that is no UTF-8 does in the text form."""
    return SURROGATE.sub("\ufffd", text)


def words_of(*found):
    """The first of `found` that is text and not blank, cleaned and cut to WORDS; or None."""
    for value in found:
        if isinstance(value, str) and value.strip():
            return clean(value)[:WORDS]
    return None


def objects(raw):
    """Every line of `raw` that is not blank, parsed; or the word for why one is not."""
    found = []
    for line in bytes(raw).split(b"\n"):
        if not line.strip():
            continue
        try:
            found.append(parsed(line))
        except UnicodeError:
            return None, "no_utf8"
        except ValueError:
            return None, "no_json"
    return found, None


def unwrap(named, raw):
    """What a seat printed in the form it is signed to print, taken apart: `answer`, the
    seat's own final text, or None; `record`, what the CLI stated of its usage; `words`,
    what the form itself says of a run that failed, or None; and `why`, a key of WHYS,
    where there is no answer.

    An answer is taken only from the one closing line of the CLI (for codex: from the
    message right before it), and only when all of what was printed has exactly one
    such line and it is the last. A line that a process the seat started prints in the
    same shape makes two, and so no answer: never an answer of that process's making.
    Answer and record are apart: an envelope that is sound gives its answer whatever
    its usage looks like, and a closing line that is sound states its tokens also for a
    run that did not succeed."""
    if named not in NAMED:
        return Unwrapped(None, none("no_form"), None, "no_form")
    nothing = none("no_answer_form", named)
    if not isinstance(raw, (bytes, bytearray)):
        return Unwrapped(None, nothing, None, "no_json")
    if named == AGY_JSON:
        try:
            line = parsed(raw)
        except UnicodeError:
            return Unwrapped(None, nothing, None, "no_utf8")
        except ValueError:
            return Unwrapped(None, nothing, None, "no_json")
        record = record_of(named, line)
        if line.get("status") != "SUCCESS":
            return Unwrapped(None, record, words_of(line.get("error"), line.get("message")), "not_success")
        if not isinstance(line.get("response"), str):
            return Unwrapped(None, record, None, "no_answer")
        return Unwrapped(clean(line["response"]), record, None, None)
    lines, why = objects(raw)
    if lines is None:
        return Unwrapped(None, nothing, None, why)
    closing = "result" if named == CLAUDE_STREAM else "turn.completed"
    at = [index for index, line in enumerate(lines) if line.get("type") == closing]
    failed = [line for line in lines if line.get("type") in ("turn.failed", "error")] if named == CODEX_JSONL else []
    said = next((found for found in (words_of(line.get("message"), line["error"].get("message")
                                              if isinstance(line.get("error"), dict) else None)
                                     for line in failed) if found), None)
    if not at:
        return Unwrapped(None, nothing, said, "not_success" if failed else "no_closing")
    if len(at) > 1 or (named == CODEX_JSONL and sum(1 for line in lines if line.get("type") == "turn.started") > 1):
        return Unwrapped(None, nothing, said, "closing_twice")
    if at[0] != len(lines) - 1:
        return Unwrapped(None, nothing, said, "closing_not_last")
    last = lines[-1]
    record = record_of(named, last)
    if named == CLAUDE_STREAM:
        if last.get("subtype") != "success" or last.get("is_error") is not False:
            return Unwrapped(None, record, words_of(last.get("result")) if last.get("is_error") is True else None,
                             "not_success")
        if not isinstance(last.get("result"), str):
            return Unwrapped(None, record, None, "no_answer")
        return Unwrapped(clean(last["result"]), record, None, None)
    if failed:
        return Unwrapped(None, record, said, "not_success")
    before = lines[-2] if len(lines) > 1 else {}
    item = before.get("item") if before.get("type") == "item.completed" else None
    if not isinstance(item, dict) or item.get("type") != "agent_message" or not isinstance(item.get("text"), str):
        # A command or a note of another kind after the last message: the run did not end on an answer.
        return Unwrapped(None, record, None, "no_answer")
    return Unwrapped(clean(item["text"]), record, None, None)


def tail(named, end, wrapped):
    """The record alone, from the end of a pipe that gave more than the host holds: the
    last line of `end`, where it is whole and is the form's closing line. Never an
    answer, and whether another such line stood before the end is not seen here. agy
    prints one object from its first byte, so its end states nothing."""
    if named not in NAMED:
        return none("no_form")
    if named == AGY_JSON:
        return none("too_large", named)
    if not isinstance(end, (bytes, bytearray)):
        return none("no_figure", named)
    lines = bytes(end).split(b"\n")
    if wrapped:
        lines = lines[1:]  # the first may be the end of a line whose beginning was let go
    lines = [line for line in lines if line.strip()]
    if not lines:
        return none("too_large" if wrapped else "no_figure", named)
    try:
        last = parsed(lines[-1])
    except ValueError:  # UnicodeError is one
        return none("no_figure", named)
    if last.get("type") != ("result" if named == CLAUDE_STREAM else "turn.completed"):
        return none("no_figure", named)
    return record_of(named, last)


def end_rolled(held, chunk):
    """The rolling end of a pipe for `tail`: what `end_of` reads. Kept in one buffer that
    is cut back to END when it passes twice that, so that many small chunks copy each
    byte a bounded number of times."""
    kept, wrapped = held if held is not None else (bytearray(), False)
    kept += chunk
    if len(kept) > 2 * END:
        del kept[:len(kept) - END]
        wrapped = True
    return kept, wrapped


def end_of(held):
    """`(bytes, wrapped)` of what `end_rolled` holds: at most END bytes."""
    kept, wrapped = held if held is not None else (b"", False)
    return bytes(kept[-END:]), wrapped or len(kept) > END


def kinds_checked(named, stated):
    """Whether `stated` is counts by kind as a record of the form `named` may hold them."""
    return (isinstance(stated, dict) and bool(stated) and set(stated) <= set(KINDS[named])
            and all(type(value) is int and 0 <= value <= BOUND for value in stated.values()) and apart(stated))


def money(value):
    return type(value) is int and 0 <= value <= COST_BOUND


def checked(record):
    """A record as it may stand in the state or be shown: the shapes the readers here
    give and no other. Anything else is None."""
    if not isinstance(record, dict):
        return None
    named = record.get("form", CODEX_TEXT)
    if not isinstance(named, str) or named not in FORMS:
        return None
    why = record.get("not_reported")
    if set(record) <= {"form", "not_reported"} and isinstance(why, str) and why in REASONS:
        return record
    if "form" not in record or "stated" not in record or not kinds_checked(named, record["stated"]):
        return None
    if named != CLAUDE_STREAM:
        return record if set(record) == {"form", "stated"} else None
    if not set(record) <= {"form", "stated", "stated_cost_micro_usd", "cost_basis", "models"}:
        return None
    if "stated_cost_micro_usd" in record and not money(record["stated_cost_micro_usd"]):
        return None
    rows = record.get("models")
    if "models" in record:
        if not isinstance(rows, list) or not 1 <= len(rows) <= MODELS:
            return None
        for row in rows:
            if (not isinstance(row, dict) or not {"model", "stated"} <= set(row)
                    or not set(row) <= {"model", "stated", "stated_cost_micro_usd", "cost_basis"}
                    or not isinstance(row["model"], str) or not MODEL.match(row["model"])
                    or not kinds_checked(named, row["stated"])
                    or ("stated_cost_micro_usd" in row and not money(row["stated_cost_micro_usd"]))
                    or ("cost_basis" in row and not (isinstance(row["cost_basis"], str)
                                                     and BASIS.match(row["cost_basis"])))):
                return None
        if len({row["model"] for row in rows}) != len(rows):
            return None
    if "cost_basis" in record:
        # The basis of a run is what every one of its rows says, and of no rows there is none.
        basis = record["cost_basis"]
        if not isinstance(basis, str) or not rows or any(row.get("cost_basis") != basis for row in rows):
            return None
    return record


def total(record):
    """The one total a record states, or None: never 0 for a figure that is not there,
    and never a sum of kinds for a form that states no total."""
    record = checked(record)
    return record["stated"].get("total") if record is not None and "stated" in record else None


RECORD_KEYS = ("form", "stated", "not_reported", "stated_cost_micro_usd", "cost_basis", "models")


def summed(runs, *names):
    """Sums of run rows by the keys `names`, in the order the groups first appear. For
    each group: `runs`, how many there were; `kinds`, for each kind any run stated, the
    sum and of how many runs it is; `total` and `counted`, the same for the kind `total`
    (None and 0 where no run stated one); and, where a run stated a cost, `stated_cost`
    with the sum in micro-dollars, of how many runs it is, and the basis when every one
    of those runs gave the same. Nothing is summed across kinds."""
    groups, costs = {}, {}
    for run in runs:
        key = tuple(run.get(name) for name in names)
        row = groups.setdefault(key, dict({name: run.get(name) for name in names}, total=None, counted=0, runs=0,
                                          kinds={}))
        row["runs"] += 1
        record = checked({name: run[name] for name in RECORD_KEYS if name in run})
        if record is None or "stated" not in record:
            continue
        for kind in ORDER:
            if kind in record["stated"]:
                held = row["kinds"].setdefault(kind, dict(sum=0, counted=0))
                held["sum"], held["counted"] = held["sum"] + record["stated"][kind], held["counted"] + 1
        if "total" in record["stated"]:
            row["total"], row["counted"] = (row["total"] or 0) + record["stated"]["total"], row["counted"] + 1
        if "stated_cost_micro_usd" in record:
            held = costs.setdefault(key, dict(micro_usd=0, counted=0, bases=set()))
            held["micro_usd"], held["counted"] = held["micro_usd"] + record["stated_cost_micro_usd"], held["counted"] + 1
            held["bases"].add(record.get("cost_basis"))
    for key, held in costs.items():
        bases = held.pop("bases")
        if len(bases) == 1 and None not in bases:
            held["basis"] = bases.pop()
        groups[key]["stated_cost"] = held
    return list(groups.values())
