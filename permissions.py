"""Permission policy for monstar tools.

Modes:
    read-only  - only read tools run; writes and shell are denied.
    ask        - read tools run; writes and shell require approval.
    auto       - everything runs without asking (except deny-globs).
"""

import fnmatch
import os

READ_TOOLS = {"read_file", "list_files", "search_files"}
WRITE_TOOLS = {"write_file", "edit_file"}
EXEC_TOOLS = {"run_shell"}

MODES = ("read-only", "ask", "auto")

DEFAULT_DENY = [
    ".env",
    "**/.env",
    "**/*.env",
    "**/secrets*",
    "**/.git/**",
    "**/.ssh/**",
    "**/id_rsa*",
    "**/id_ed25519*",
]


def _normalize(path):
    return os.path.expanduser(str(path or "")).replace(os.sep, "/")


def _matches_any(path, globs):
    p = _normalize(path)
    if not p:
        return False
    base = os.path.basename(p)
    for g in globs:
        g = g.replace(os.sep, "/")
        if fnmatch.fnmatch(p, g) or fnmatch.fnmatch(base, g):
            return True
        stripped = g.lstrip("*/")
        if stripped and (p == stripped or p.endswith("/" + stripped)):
            return True
    return False


class Permissions:
    def __init__(self, mode="ask", deny=None):
        self.mode = mode if mode in MODES else "ask"
        self.deny = list(deny if deny is not None else DEFAULT_DENY)

    def check(self, tool, args):
        """Return one of: 'allow', 'deny', 'ask'."""
        args = args or {}
        target = args.get("path") or args.get("file_path") or ""
        if target and _matches_any(target, self.deny):
            return "deny"

        if tool == "run_shell":
            cmd = str(args.get("command", ""))
            for g in self.deny:
                needle = g.replace("**/", "").replace("**", "").strip("/*")
                if needle and needle in cmd:
                    return "deny"

        if tool in READ_TOOLS:
            return "allow"
        if self.mode == "read-only":
            return "deny"
        if self.mode == "auto":
            return "allow"
        return "ask"
