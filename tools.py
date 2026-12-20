"""Tool implementations for the agent. All paths are relative to the process cwd."""

import os
import re
import subprocess

MAX_READ_LINES = 2000
MAX_OUTPUT_CHARS = 8000
MAX_LIST_ENTRIES = 2000
MAX_SEARCH_RESULTS = 100

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache"}

# Risk class per tool, used by the permission policy.
RISK = {
    "read_file": "read",
    "list_files": "read",
    "search_files": "read",
    "write_file": "write",
    "edit_file": "write",
    "run_shell": "exec",
}


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text)} chars total]"


def read_file(path: str, offset: int = 1, limit: int = MAX_READ_LINES) -> str:
    """Read a text file; return numbered lines (1-based)."""
    try:
        with open(path, "r", errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        return f"ERROR: {e}"

    total = len(lines)
    chunk = lines[offset - 1 : offset - 1 + limit]
    out = [f"{i}: {line.rstrip(chr(10))}" for i, line in enumerate(chunk, start=offset)]
    result = "\n".join(out) if out else "(empty file or offset past end)"
    if offset - 1 + limit < total:
        result += f"\n... [showing {offset}-{min(offset - 1 + limit, total)} of {total} lines]"
    return result


def write_file(path: str, content: str) -> str:
    """Create or overwrite a file with the given content."""
    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
    except OSError as e:
        return f"ERROR: {e}"
    return f"Wrote {len(content)} chars to {path}"


def edit_file(path: str, old_string: str, new_string: str) -> str:
    """Replace an exact text match in a file. Fails if the match is not unique."""
    try:
        with open(path, "r") as f:
            text = f.read()
    except OSError as e:
        return f"ERROR: {e}"

    count = text.count(old_string)
    if count == 0:
        return "ERROR: old_string not found in file (check whitespace/indentation exactly)"
    if count > 1:
        return f"ERROR: old_string matches {count} places; include more surrounding context to make it unique"

    with open(path, "w") as f:
        f.write(text.replace(old_string, new_string))
    return f"Edited {path} (1 replacement)"


def run_shell(command: str, timeout: int = 120) -> str:
    """Run a shell command in the current working directory; return exit code + output."""
    try:
        proc = subprocess.run(
            command, shell=True, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return f"ERROR: command timed out after {timeout}s"

    parts = [f"$ {command}", f"(exit code: {proc.returncode})"]
    if proc.stdout:
        parts.append(_truncate(proc.stdout))
    if proc.stderr:
        parts.append(f"stderr:\n{_truncate(proc.stderr)}")
    return "\n".join(parts)


def list_files(path: str = ".", depth: int = 2) -> str:
    """List files under a directory, up to `depth` levels deep."""
    try:
        base = os.path.abspath(os.path.expanduser(path))
    except OSError as e:
        return f"ERROR: {e}"
    if not os.path.isdir(base):
        return f"ERROR: not a directory: {path}"

    base_depth = base.rstrip(os.sep).count(os.sep)
    out = []
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        cur_depth = root.rstrip(os.sep).count(os.sep) - base_depth
        if cur_depth >= depth:
            dirs[:] = []
        rel = os.path.relpath(root, base)
        prefix = "" if rel == "." else rel + "/"
        for name in sorted(files):
            out.append(prefix + name)
            if len(out) >= MAX_LIST_ENTRIES:
                out.append(f"... [truncated at {MAX_LIST_ENTRIES} entries]")
                return "\n".join(out)
    return "\n".join(out) if out else "(empty)"


def search_files(pattern: str, path: str = ".", max_results: int = MAX_SEARCH_RESULTS) -> str:
    """Search file contents under a directory with a regular expression."""
    try:
        rx = re.compile(pattern)
    except re.error as e:
        return f"ERROR: bad regex {pattern!r}: {e}"

    base = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(base):
        return f"ERROR: not a directory: {path}"

    hits = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            fp = os.path.join(root, name)
            try:
                if os.path.getsize(fp) > 2_000_000:
                    continue
                with open(fp, "r", errors="ignore") as f:
                    for lineno, line in enumerate(f, 1):
                        if rx.search(line):
                            rel = os.path.relpath(fp, base)
                            hits.append(f"{rel}:{lineno}: {line.rstrip()[:200]}")
                            if len(hits) >= max_results:
                                hits.append(f"... [stopped at {max_results} matches]")
                                return "\n".join(hits)
            except (OSError, UnicodeDecodeError):
                continue

    return "\n".join(hits) if hits else f"No matches for {pattern!r} under {path}"
