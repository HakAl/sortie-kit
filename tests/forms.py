"""What the three built-in CLIs print in the forms a seat can be signed to print, for tests.

Shaped as the captures of one real call each (claude `--print --output-format stream-json
--verbose`, codex `exec --json`, agy `--print --output-format json`), cut small, with paths,
ids and what a hook printed made neutral. Nothing here is a real session.
"""
import json

CLAUDE, CODEX, AGY = "claude-stream", "codex-jsonl", "agy-json"
# One line that stands only where the CLI's own stream holds it and never in an answer: what a
# hook of the user's printed. No note, quote, evidence or report may hold it.
PLANTED = "PLANTED-7f3a-line-of-a-hook-of-the-users-own"
ANSWER = "The work is done.\nNothing is left open.\n"


def lines(*objects):
    return b"".join(json.dumps(item).encode() + b"\n" for item in objects)


def claude_usage():
    return {"input_tokens": 6, "cache_creation_input_tokens": 40679, "cache_read_input_tokens": 62414,
            "output_tokens": 5274, "output_tokens_details": {"thinking_tokens": 3882},
            "server_tool_use": {"web_search_requests": 0}, "service_tier": "standard",
            "iterations": [{"input_tokens": 2, "output_tokens": 4084, "type": "message"}]}


def claude_model(**changes):
    return dict({"inputTokens": 6, "outputTokens": 5274, "cacheReadInputTokens": 62414,
                 "cacheCreationInputTokens": 40679, "webSearchRequests": 0, "costUSD": 0.2217094,
                 "contextWindow": 1000000, "thinkingTokens": 3882, "costBasis": "list"}, **changes)


def claude_result(answer=ANSWER, **changes):
    """The closing line of a claude stream."""
    return dict({"type": "result", "subtype": "success", "is_error": False, "result": answer, "num_turns": 8,
                 "duration_ms": 51321, "total_cost_usd": 0.2217094, "usage": claude_usage(),
                 "modelUsage": {"claude-sonnet-5-5": claude_model()}, "terminal_reason": "completed",
                 "credential_expires_at": "2026-12-16T14:56:01.589Z"}, **changes)


CLAUDE_HEAD = (
    {"type": "system", "subtype": "hook_started", "hook_name": "SessionStart:startup", "session_id": "s-1"},
    {"type": "system", "subtype": "hook_response", "hook_name": "SessionStart:startup", "exit_code": 0,
     "output": PLANTED + "\n", "stdout": PLANTED + "\n", "stderr": "", "session_id": "s-1"},
    {"type": "system", "subtype": "init", "cwd": "/work/repo", "tools": ["Read", "Bash"], "model": "claude-sonnet-5-5",
     "messaging_socket_path": "/tmp/socket-1", "session_id": "s-1"},
    {"type": "assistant", "message": {"id": "msg_1", "content": [{"type": "tool_use", "name": "Read",
                                                                   "input": {"file_path": "/work/repo/a.py"}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "content": "def a():\n    return 1\n"}]}},
    {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 12, "estimated_tokens_delta": 12},
    {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
)


def claude(answer=ANSWER, *, before=(), **changes):
    """A whole claude stream that ends with its one result line."""
    return lines(*CLAUDE_HEAD, *before, {"type": "assistant", "message": {"id": "msg_2", "content": [
        {"type": "text", "text": answer}]}}, claude_result(answer, **changes))


CLAUDE_STATED = dict(input=6, cache_read=62414, cache_write=40679, output=5274, thinking=3882)
CLAUDE_RECORD = dict(form=CLAUDE, stated=CLAUDE_STATED, stated_cost_micro_usd=221709, cost_basis="list",
                     models=[dict(model="claude-sonnet-5-5", stated=CLAUDE_STATED, stated_cost_micro_usd=221709,
                                  cost_basis="list")])


def codex_usage(**changes):
    return dict({"input_tokens": 246984, "cached_input_tokens": 218112, "cache_write_input_tokens": 0,
                 "output_tokens": 1297, "reasoning_output_tokens": 582}, **changes)


def message(text, number=1):
    return {"type": "item.completed", "item": {"id": "item_" + str(number), "type": "agent_message", "text": text}}


def command(output, number=2):
    return {"type": "item.completed", "item": {"id": "item_" + str(number), "type": "command_execution",
                                                "command": "/bin/zsh -lc 'cat a.py'", "aggregated_output": output,
                                                "exit_code": 0, "status": "completed"}}


CODEX_HEAD = ({"type": "thread.started", "thread_id": "t-1"}, {"type": "turn.started"},
              message("I will read the file first.", 0),
              {"type": "item.started", "item": {"id": "item_1", "type": "command_execution", "status": "in_progress"}},
              command(PLANTED + "\ndef a():\n    return 1\n", 1))


def codex(answer=ANSWER, *, before=(), usage=None):
    """A whole codex stream: notes and commands, the final message, and the one closing line."""
    return lines(*CODEX_HEAD, *before, message(answer, 9),
                 {"type": "turn.completed", "usage": codex_usage() if usage is None else usage})


CODEX_STATED = dict(input=246984, cached_input=218112, cache_write=0, output=1297, reasoning=582)
CODEX_RECORD = dict(form=CODEX, stated=CODEX_STATED)


def agy(answer=ANSWER, **changes):
    """The one object agy prints."""
    return json.dumps(dict({"conversation_id": "c-1", "status": "SUCCESS", "response": answer,
                            "duration_seconds": 19.463223, "num_turns": 1,
                            "usage": {"input_tokens": 12423, "output_tokens": 1600, "thinking_tokens": 1598,
                                      "cache_read_tokens": 0, "total_tokens": 14023}}, **changes)).encode() + b"\n"


AGY_STATED = dict(input=12423, cache_read=0, output=1600, thinking=1598, total=14023)
AGY_RECORD = dict(form=AGY, stated=AGY_STATED)

STREAMS = {CLAUDE: claude, CODEX: codex, AGY: agy}
RECORDS = {CLAUDE: CLAUDE_RECORD, CODEX: CODEX_RECORD, AGY: AGY_RECORD}
