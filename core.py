"""Shared agent loop for monstar, used by the CLI and the web UI.

The loop drives an OpenAI-compatible chat model, executes tool calls, and asks
the permission policy / user before risky actions. It emits structured events
so either front end can render what is happening.
"""

import json
import re

from permissions import Permissions
from tools import (
    edit_file,
    list_files,
    read_file,
    run_shell,
    search_files,
    write_file,
)

MAX_STEPS_PER_TURN = 25
REPEAT_LIMIT = 3

SYSTEM_PROMPT = """You are a personal coding agent running on the user's machine.
You accomplish tasks by calling tools: read_file, write_file, edit_file,
run_shell, list_files, search_files.

Rules:
- Use tools to do real work; never claim you did something without calling the tool.
- Read a file before editing it. For edits, old_string must match exactly (indentation included).
- Prefer list_files and search_files to find your way around a repo before changing things.
- Run commands to verify your work when it matters.
- When the task is complete, reply with a short summary of what you did and any results.
- If something fails, say so plainly and try a different approach."""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file. Returns numbered lines (1-based). Use offset/limit for large files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "description": "First line to read (1-based)"},
                    "limit": {"type": "integer", "description": "Max lines to read (default 2000)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file with the given full content. Creates parent directories.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact text match in a file. Fails unless old_string matches exactly once.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string", "description": "Exact text to find (must be unique in file)"},
                    "new_string": {"type": "string"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "Run a shell command in the current working directory. Returns exit code and output.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "integer", "description": "Seconds before killing the command (default 120)"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files under a directory, up to a given depth. Skips .git and caches.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory to list (default .)"},
                    "depth": {"type": "integer", "description": "How many levels deep (default 2)"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Search file contents under a directory using a regular expression.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regular expression to search for"},
                    "path": {"type": "string", "description": "Directory to search (default .)"},
                    "max_results": {"type": "integer", "description": "Maximum matches to return (default 100)"},
                },
                "required": ["pattern"],
            },
        },
    },
]

TOOL_FUNCS = {
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "run_shell": run_shell,
    "list_files": list_files,
    "search_files": search_files,
}

# Fallback for models that emit tool calls as JSON text instead of the tools API.
JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def call_tool(name, args):
    func = TOOL_FUNCS.get(name)
    if func is None:
        return f"ERROR: unknown tool '{name}'"
    try:
        return func(**args) if isinstance(args, dict) else f"ERROR: bad args for {name}"
    except TypeError as e:
        return f"ERROR: bad arguments for {name}: {e}"


def parse_text_tool_call(content):
    """Fallback: find a JSON tool call in plain text.

    Accepts {"tool": name, "args": {...}} or Qwen-style
    {"name": name, "arguments": {...}} (arguments may be a JSON string).
    """
    for match in JSON_BLOCK_RE.finditer(content or ""):
        try:
            obj = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        name = obj.get("tool") or obj.get("name")
        if name not in TOOL_FUNCS:
            continue
        args = obj.get("args", obj.get("arguments")) or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        return name, args if isinstance(args, dict) else {}
    return None


def _noop_emit(_event):
    pass


def _auto_approve(_name, _args):
    return True


def _never_stop():
    return False


def _noop_response(_resp):
    pass


class Agent:
    """Stateful agent session: conversation history + tool loop."""

    def __init__(self, llm, permissions=None, approve=None, emit=None,
                 max_retries=REPEAT_LIMIT, should_stop=None, on_response=None):
        self.llm = llm
        self.permissions = permissions or Permissions()
        self.approve = approve or _auto_approve
        self.emit = emit or _noop_emit
        self.should_stop = should_stop or _never_stop
        self.on_response = on_response or _noop_response
        self.max_retries = max(1, int(max_retries))
        self.messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        self._turn_calls = {}

    def _next_message(self):
        """Ask the model for the next message, streaming deltas to emit().

        Returns (message_dict, streamed_text_flag).
        """
        stream = getattr(self.llm, "stream_message", None)
        if stream is None:
            # Older/minimal LLM objects: one-shot fallback.
            msg = self.llm.message(self.messages, tools=TOOLS)
            reasoning = msg.get("reasoning_content") or msg.get("reasoning")
            if reasoning:
                self.emit({"type": "reasoning", "text": str(reasoning)})
            return msg, False

        gen = stream(
            self.messages,
            tools=TOOLS,
            should_stop=self.should_stop,
            on_response=self.on_response,
        )
        while True:
            try:
                ev = next(gen)
            except StopIteration as stop:
                return stop.value, True
            etype = ev.get("type")
            if etype == "reasoning_delta":
                self.emit({"type": "reasoning_delta", "text": ev.get("text") or ""})
            elif etype == "text_delta":
                self.emit({"type": "text_delta", "text": ev.get("text") or ""})

    def reset(self):
        self.messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        self._turn_calls = {}

    def run_turn(self, user_text):
        """Run one user turn until the model answers in plain text."""
        self.messages.append({"role": "user", "content": user_text})
        self._turn_calls = {}

        for _ in range(MAX_STEPS_PER_TURN):
            msg, streamed = self._next_message()

            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                content = msg.get("content") or ""
                parsed = parse_text_tool_call(content)
                if parsed:
                    name, args = parsed
                    if not self._handle_call(name, args, assistant_content=content):
                        return
                    continue
                if not streamed and content:
                    self.emit({"type": "text", "text": content})
                self.messages.append({"role": "assistant", "content": content})
                return

            self.messages.append({
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": tc["function"]["arguments"],
                        },
                    }
                    for tc in tool_calls
                ],
            })
            for tc in tool_calls:
                name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                if not self._handle_call(name, args, tool_call_id=tc["id"]):
                    return

        self.emit({"type": "stopped", "reason": "hit max tool steps this turn"})

    def _handle_call(self, name, args, tool_call_id=None, assistant_content=None):
        """Execute one tool call with policy + approval. Returns False to stop."""
        key = name + ":" + json.dumps(args, sort_keys=True, default=str)
        self._turn_calls[key] = self._turn_calls.get(key, 0) + 1
        if self._turn_calls[key] > self.max_retries:
            self.emit({
                "type": "stopped",
                "reason": f"repeated call to {name} with identical arguments",
            })
            return False

        self.emit({"type": "tool_call", "name": name, "args": args})
        decision = self.permissions.check(name, args)

        if decision == "deny":
            result = f"DENIED by policy: {name} is not permitted."
            self.emit({"type": "denied", "name": name, "args": args})
        elif decision == "ask":
            self.emit({"type": "approval_needed", "name": name, "args": args})
            if not self.approve(name, args):
                result = f"DENIED by user: {name} was not approved."
                self.emit({"type": "denied", "name": name, "args": args})
            else:
                result = call_tool(name, args)
        else:
            result = call_tool(name, args)

        self.emit({"type": "tool_result", "name": name, "result": result})

        if tool_call_id:
            self.messages.append({
                "role": "tool",
                "tool_call_id": tool_call_id,
                "content": str(result),
            })
        else:
            self.messages.append({"role": "assistant", "content": assistant_content or ""})
            self.messages.append({
                "role": "user",
                "content": f"Tool {name} result:\n{result}\n\nContinue the task.",
            })
        return True
