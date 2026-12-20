"""Personal coding agent: terminal REPL that chats with a local LLM and can use tools.

Usage:
    python3 agent.py            # uses config.json (base_url + model + mode)
    /model <name>               # switch models at runtime
    /mode read-only|ask|auto    # change the permission mode
    /reset                      # clear conversation history
    /cd <dir>                   # change working directory for file/shell tools
    /exit                       # quit
"""

import json
import os

from core import MAX_STEPS_PER_TURN, Agent
from llm import LLM
from permissions import MODES, Permissions

HERE = os.path.dirname(os.path.abspath(__file__))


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
        "mode": os.environ.get("AGENT_MODE", cfg.get("mode", "ask")),
        "max_retries": cfg.get("max_retries", 3),
        "deny": cfg.get("deny"),
    }


def _short(args, limit=80):
    s = json.dumps(args)
    return s if len(s) <= limit else s[:limit] + "..."


def make_approver():
    def approve(name, args):
        answer = input(f"  allow {name}({_short(args)})? [y/N] ").strip().lower()
        return answer in ("y", "yes")

    return approve


def make_emitter():
    def emit(event):
        kind = event.get("type")
        if kind == "text":
            print(event.get("text", ""))
        elif kind == "tool_call":
            print(f"  -> {event['name']}({_short(event.get('args', {}))})")
        elif kind == "denied":
            print(f"  [denied] {event['name']}")
        elif kind == "stopped":
            print(f"  [stopped: {event.get('reason')}]")

    return emit


def main():
    cfg = load_config()
    llm = LLM(cfg["base_url"], cfg["model"])
    permissions = Permissions(mode=cfg["mode"], deny=cfg["deny"])
    agent = Agent(llm, permissions=permissions, approve=make_approver(), emit=make_emitter(), max_retries=cfg["max_retries"])

    print(f"monstar | model: {cfg['model']} | {cfg['base_url']} | mode: {permissions.mode}")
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
            agent.reset()
            print("  history cleared")
            continue
        if user == "/help":
            print("  /model <name> - switch model | /mode <read-only|ask|auto> - permission mode")
            print("  /reset - clear history | /cd <dir> - change dir | /exit")
            continue
        if user.startswith("/model "):
            llm.model = user.split()[1]
            print(f"  model -> {llm.model}")
            continue
        if user.startswith("/mode "):
            new_mode = user.split()[1]
            if new_mode in MODES:
                permissions.mode = new_mode
                print(f"  mode -> {permissions.mode}")
            else:
                print(f"  unknown mode (choose: {', '.join(MODES)})")
            continue
        if user.startswith("/cd "):
            target = os.path.expanduser(user.split()[1])
            if os.path.isdir(target):
                os.chdir(target)
                print(f"  cwd -> {os.getcwd()}")
            else:
                print("  not a directory")
            continue

        try:
            agent.run_turn(user)
        except RuntimeError as e:
            print(f"  ERROR: {e}")
            agent.messages.pop()  # drop the failed user turn

    print("bye")


if __name__ == "__main__":
    main()
