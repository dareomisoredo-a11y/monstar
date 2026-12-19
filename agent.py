"""Personal coding agent: terminal REPL that chats with a local LLM and can use tools.

Usage:
    python3 agent.py            # uses config.json (base_url + model)
    /model <name>               # switch models at runtime
    /reset                      # clear conversation history
    /cd <dir>                   # change working directory for file/shell tools
    /exit                       # quit
"""

import json
import os
import re
import sys

from llm import LLM
from tools import edit_file, read_file, run_shell, write_file

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_STEPS_PER_TURN = 25

SYSTEM_PROMPT = """You are a personal coding agent running in the user's terminal.
You accomplish tasks by calling tools: read_file, write_file, edit_file, run_shell.

Rules:
- Use tools to do real work; never claim you did something without calling the tool.
- Read a file before editing it. For edits, old_string must match exactly (indentation included).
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
]

TOOL_FUNCS = {
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "run_shell": run_shell,
}

# Fallback for models that emit tool calls as JSON text instead of the tools API.
JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def load_config():
    path = os.path.join(HERE, "config.json")
    try:
        with open(path) as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError):
        cfg = {}
    return {
        "base_url": os.environ.get("AGENT_BASE_URL", cfg.get("base_url", "http://localhost:1234/v1")),
        "model": os.environ.get("AGENT_MODEL", cfg.get("model", "qwen3.8-27b-mlx")),
    }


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


def run_turn(llm, messages):
    """One user turn: loop tool calls until the model answers in plain text."""
    for _ in range(MAX_STEPS_PER_TURN):
        msg = llm.message(messages, tools=TOOLS)

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            content = msg.get("content") or ""
            parsed = parse_text_tool_call(content)
            if parsed:
                name, args = parsed
                print(f"  -> {name}({_short(args)})")
                result = call_tool(name, args)
                messages.append({"role": "assistant", "content": content})
                messages.append({
                    "role": "user",
                    "content": f"Tool {name} result:\n{result}\n\nContinue the task.",
                })
                continue
            print(content)
            messages.append({"role": "assistant", "content": content})
            return

        # Record the assistant message with its tool calls, then run each.
        messages.append({
            "role": "assistant",
            "content": msg.get("content") or "",
            "tool_calls": [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["function"]["name"], "arguments": tc["function"]["arguments"]},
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
            print(f"  -> {name}({_short(args)})")
            result = call_tool(name, args)
            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": str(result),
            })

    print("  [stopped: hit max tool steps this turn]")


def _short(args, limit=80):
    s = json.dumps(args)
    return s if len(s) <= limit else s[:limit] + "..."


def main():
    cfg = load_config()
    llm = LLM(cfg["base_url"], cfg["model"])
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    print(f"monstar | model: {cfg['model']} | {cfg['base_url']}")
    print(f"cwd: {os.getcwd()}  (type /help for commands)")

    while True:
        try:
            user = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not user:
            continue
        if user == "/exit":
            break
        if user == "/reset":
            messages = [{"role": "system", "content": SYSTEM_PROMPT}]
            print("  history cleared")
            continue
        if user == "/help":
            print("  /model <name> - switch model | /reset - clear history | /cd <dir> - change dir | /exit")
            continue
        if user.startswith("/model "):
            llm.model = user.split()[1]
            print(f"  model -> {llm.model}")
            continue
        if user.startswith("/cd "):
            target = os.path.expanduser(user.split()[1])
            if os.path.isdir(target):
                os.chdir(target)
                print(f"  cwd -> {os.getcwd()}")
            else:
                print("  not a directory")
            continue

        messages.append({"role": "user", "content": user})
        try:
            run_turn(llm, messages)
        except RuntimeError as e:
            print(f"  ERROR: {e}")
            messages.pop()  # drop the failed user turn

    print("bye")


if __name__ == "__main__":
    main()
