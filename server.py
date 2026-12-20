"""Monstar web server — stdlib only.

Serves the UI in ui/ and exposes a small JSON + SSE API around core.Agent.

Usage:
    python3 server.py [port]          # default 8123, binds 127.0.0.1 only

Security notes:
- Binds 127.0.0.1 only.
- Every /api/* request must send X-Monstar-Token (generated per run, injected
  into the served index.html).
- File APIs are confined to the workspace directory and honor the deny-globs.
"""

import json
import mimetypes
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core import Agent
from llm import LLM
from permissions import DEFAULT_DENY, MODES, Permissions, _matches_any

HERE = os.path.dirname(os.path.abspath(__file__))
UI_DIR = os.path.join(HERE, "ui")
DATA_DIR = os.path.join(HERE, ".monstar")
DB_PATH = os.path.join(DATA_DIR, "sessions.db")
WORKSPACE = os.path.realpath(os.getcwd())

TOKEN = os.environ.get("MONSTAR_TOKEN") or secrets.token_urlsafe(24)
MAX_BODY = 2 * 1024 * 1024
MAX_TREE_ENTRIES = 1200
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_UNTRACKED_BYTES = 200 * 1024
SKIP_NAMES = {".git", ".monstar", ".DS_Store", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache"}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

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
        "deny": cfg.get("deny") if isinstance(cfg.get("deny"), list) else list(DEFAULT_DENY),
    }


CONFIG = load_config()
PERMS = Permissions(mode=CONFIG["mode"], deny=CONFIG["deny"])
CONFIG_LOCK = threading.Lock()


def git(*args, timeout=15):
    try:
        return subprocess.run(
            ["git", "-C", WORKSPACE, *args],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def config_payload():
    models = []
    try:
        req = urllib.request.Request(CONFIG["base_url"].rstrip("/") + "/models", method="GET")
        with urllib.request.urlopen(req, timeout=2) as resp:
            data = json.loads(resp.read().decode())
        models = [m.get("id") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
    except Exception:
        pass
    if CONFIG["model"] not in models:
        models.insert(0, CONFIG["model"])
    branch = ""
    g = git("rev-parse", "--abbrev-ref", "HEAD")
    if g is not None and g.returncode == 0:
        branch = g.stdout.strip()
    return {
        "model": CONFIG["model"],
        "mode": CONFIG["mode"],
        "base_url": CONFIG["base_url"],
        "models": models,
        "workspace": WORKSPACE,
        "workspace_name": os.path.basename(WORKSPACE) or WORKSPACE,
        "git_branch": branch,
    }


# --------------------------------------------------------------------------
# SQLite session store
# --------------------------------------------------------------------------

DB_LOCK = threading.Lock()


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    messages TEXT NOT NULL
                )"""
            )
            conn.commit()
        finally:
            conn.close()


def db_list_sessions():
    with DB_LOCK:
        conn = _db()
        try:
            rows = conn.execute(
                "SELECT id, title, created_at, updated_at, messages FROM sessions ORDER BY updated_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def db_get_session(sid):
    with DB_LOCK:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT id, title, created_at, updated_at, messages FROM sessions WHERE id = ?", (sid,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def db_create_session():
    sid = uuid.uuid4().hex[:12]
    now = time.time()
    with DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                "INSERT INTO sessions (id, title, created_at, updated_at, messages) VALUES (?, ?, ?, ?, ?)",
                (sid, "New session", now, now, "[]"),
            )
            conn.commit()
        finally:
            conn.close()
    return {"id": sid, "title": "New session", "created_at": now, "updated_at": now, "messages": "[]"}


def db_save_session(sid, title, messages):
    now = time.time()
    with DB_LOCK:
        conn = _db()
        try:
            conn.execute(
                "UPDATE sessions SET title = ?, messages = ?, updated_at = ? WHERE id = ?",
                (title, json.dumps(messages, default=str), now, sid),
            )
            conn.commit()
        finally:
            conn.close()


def db_delete_session(sid):
    with DB_LOCK:
        conn = _db()
        try:
            conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
            conn.commit()
        finally:
            conn.close()


# --------------------------------------------------------------------------
# Session runtime: runs one Agent turn in a thread, buffers events for SSE
# --------------------------------------------------------------------------

class Cancelled(Exception):
    pass


RUNTIMES = {}
RUNTIMES_LOCK = threading.Lock()


class SessionRuntime:
    def __init__(self, sid, title, messages):
        self.id = sid
        self.title = title or "New session"
        self.cond = threading.Condition(threading.RLock())
        self.events = []
        self.seq = 0
        self.running = False
        self.cancel_event = threading.Event()
        self.pending_approval = None
        self.approval_result = None
        self.auto_allow = set()
        self._stored_messages = messages or []
        llm = LLM(CONFIG["base_url"], CONFIG["model"])
        agent = Agent(
            llm,
            permissions=PERMS,
            approve=self._approve,
            emit=self._emit,
            max_retries=CONFIG["max_retries"],
        )
        if isinstance(self._stored_messages, list) and self._stored_messages:
            agent.messages = self._stored_messages
        self.agent = agent

    # ---- agent callbacks (run on the turn thread) ----
    def _emit(self, event):
        if self.cancel_event.is_set():
            raise Cancelled()
        if event.get("type") == "approval_needed":
            return  # _approve emits the richer approval event
        self._append(event)

    def _append(self, event):
        with self.cond:
            self.seq += 1
            ev = dict(event)
            ev["seq"] = self.seq
            self.events.append(ev)
            self.cond.notify_all()

    def _approve(self, name, args):
        if self.cancel_event.is_set():
            raise Cancelled()
        if name in self.auto_allow:
            return True
        with self.cond:
            aid = uuid.uuid4().hex[:10]
            self.pending_approval = {"id": aid, "name": name, "args": args}
            self.approval_result = None
            self.seq += 1
            self.events.append(
                {"type": "approval_needed", "id": aid, "name": name, "args": args, "seq": self.seq}
            )
            self.cond.notify_all()
            while self.approval_result is None and not self.cancel_event.is_set():
                self.cond.wait(timeout=0.5)
            self.pending_approval = None
            if self.cancel_event.is_set():
                raise Cancelled()
            allow, remember = self.approval_result
            self.approval_result = None
            if allow and remember:
                self.auto_allow.add(name)
            self.seq += 1
            self.events.append(
                {"type": "approval_resolved", "id": aid, "allow": bool(allow), "remember": bool(remember), "seq": self.seq}
            )
            self.cond.notify_all()
            return bool(allow)

    # ---- turn lifecycle ----
    def start_turn(self, text):
        with self.cond:
            if self.running:
                return False
            self.running = True
            self.events = []
            self.seq = 0
            self.cancel_event.clear()
            self.pending_approval = None
            self.approval_result = None
        threading.Thread(target=self._run_turn, args=(text,), daemon=True).start()
        return True

    def _run_turn(self, text):
        snapshot = list(self.agent.messages)
        cancelled = False
        error = None
        try:
            self.agent.run_turn(text)
        except Cancelled:
            cancelled = True
            self.agent.messages = snapshot
        except Exception as e:  # LLM unreachable, malformed response, ...
            error = str(e) or e.__class__.__name__
            self.agent.messages = snapshot

        if not cancelled and not error and self.cancel_event.is_set():
            cancelled = True
            self.agent.messages = snapshot

        if error:
            self._append({"type": "error", "message": error})
        elif cancelled:
            self._append({"type": "cancelled"})
        else:
            self._append({"type": "done"})

        title = self.title
        if not title or title == "New session":
            for m in self.agent.messages:
                if m.get("role") == "user":
                    lines = str(m.get("content") or "").strip().splitlines()
                    if lines:
                        title = lines[0][:52].strip() or "New session"
                        break

        try:
            db_save_session(self.id, title, self.agent.messages)
        except Exception:
            pass

        with self.cond:
            self.title = title
            self.running = False
            self.cond.notify_all()

    def decide_approval(self, approval_id, allow, remember=False):
        with self.cond:
            if not self.pending_approval or self.pending_approval.get("id") != approval_id:
                return False
            if self.approval_result is not None:
                return False
            self.approval_result = (bool(allow), bool(remember))
            self.cond.notify_all()
            return True

    def cancel_turn(self):
        with self.cond:
            if not self.running:
                return False
            self.cancel_event.set()
            if self.pending_approval and self.approval_result is None:
                self.approval_result = (False, False)
            self.cond.notify_all()
            return True

    def snapshot_state(self):
        with self.cond:
            return {
                "running": self.running,
                "eventCount": self.seq,
                "pendingApproval": self.pending_approval,
            }


def get_runtime(sid):
    with RUNTIMES_LOCK:
        rt = RUNTIMES.get(sid)
        if rt is not None:
            return rt
        row = db_get_session(sid)
        if not row:
            return None
        try:
            messages = json.loads(row.get("messages") or "[]")
        except (TypeError, json.JSONDecodeError):
            messages = []
        rt = SessionRuntime(sid, row.get("title"), messages)
        RUNTIMES[sid] = rt
        return rt


def session_summary(row):
    rt = RUNTIMES.get(row["id"])
    return {
        "id": row["id"],
        "title": row["title"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "running": bool(rt and rt.running),
    }


# --------------------------------------------------------------------------
# Workspace helpers (confined file access)
# --------------------------------------------------------------------------

def is_denied(rel_path):
    rel = str(rel_path or "").replace(os.sep, "/").lstrip("/")
    parts = [p for p in rel.split("/") if p]
    if any(p in (".git", ".monstar", ".ssh") for p in parts):
        return True
    if rel and _matches_any(rel, CONFIG["deny"]):
        return True
    if parts and _matches_any(parts[-1], CONFIG["deny"]):
        return True
    return False


def safe_workspace_path(rel_path):
    rel = str(rel_path or "").lstrip("/")
    full = os.path.realpath(os.path.join(WORKSPACE, rel))
    if not (full == WORKSPACE or full.startswith(WORKSPACE + os.sep)):
        return None, None
    rel_norm = os.path.relpath(full, WORKSPACE).replace(os.sep, "/")
    if rel_norm != "." and is_denied(rel_norm):
        return None, None
    return full, rel_norm


def build_tree():
    entries = []

    def walk(dir_abs, depth):
        if len(entries) >= MAX_TREE_ENTRIES:
            return
        try:
            items = list(os.scandir(dir_abs))
        except OSError:
            return
        items.sort(key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
        for e in items:
            if len(entries) >= MAX_TREE_ENTRIES:
                return
            if e.name in SKIP_NAMES:
                continue
            rel = os.path.relpath(e.path, WORKSPACE).replace(os.sep, "/")
            if is_denied(rel):
                continue
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            entries.append({
                "name": e.name,
                "path": rel,
                "type": "dir" if is_dir else "file",
                "depth": depth,
            })
            if is_dir and depth < 4:
                walk(e.path, depth + 1)

    walk(WORKSPACE, 0)
    return entries


# --------------------------------------------------------------------------
# Diff parsing
# --------------------------------------------------------------------------

def parse_unified_diff(text):
    files = []
    cur = None
    old_no = new_no = 0
    hunk_re = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    for line in text.splitlines():
        if line.startswith("diff --git "):
            cur = None
            continue
        if line.startswith("+++ "):
            p = line[4:].strip()
            if p == "/dev/null":
                continue
            if p.startswith("b/"):
                p = p[2:]
            if cur is None:
                cur = {"path": p, "additions": 0, "deletions": 0, "rows": []}
                files.append(cur)
            continue
        if line.startswith("--- ") or line.startswith("index ") or line.startswith("new file mode") or line.startswith("deleted file mode") or line.startswith("similarity index") or line.startswith("rename "):
            continue
        m = hunk_re.match(line)
        if m:
            old_no, new_no = int(m.group(1)), int(m.group(2))
            continue
        if cur is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            cur["rows"].append({"t": "add", "s": line[1:], "n": new_no})
            cur["additions"] += 1
            new_no += 1
        elif line.startswith("-") and not line.startswith("---"):
            cur["rows"].append({"t": "del", "s": line[1:], "n": old_no})
            cur["deletions"] += 1
            old_no += 1
        elif line.startswith(" "):
            cur["rows"].append({"t": "ctx", "s": line[1:], "n": new_no})
            old_no += 1
            new_no += 1
        # "\ No newline at end of file" and anything else is ignored
    return files


def compute_diff():
    files = []

    diff = git("diff", "HEAD", "--no-color")
    if diff is not None and diff.returncode != 0:
        diff = git("diff", "--no-color")
    if diff is not None and diff.returncode == 0:
        files.extend(parse_unified_diff(diff.stdout))

    # Include untracked (new) text files, except vendor/config noise.
    status = git("status", "--porcelain", "-uall")
    if status is not None and status.returncode == 0:
        for line in status.stdout.splitlines():
            if not line.startswith("?? "):
                continue
            rel = line[3:].strip().strip('"')
            parts = rel.split("/")
            if any(p in (".monstar", ".git", "vendor", "node_modules") for p in parts):
                continue
            full, rel_norm = safe_workspace_path(rel)
            if not full or not os.path.isfile(full):
                continue
            try:
                if os.path.getsize(full) > MAX_UNTRACKED_BYTES:
                    continue
                with open(full, "rb") as f:
                    raw = f.read()
                if b"\x00" in raw:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            rows = []
            for i, ln in enumerate(text.splitlines()[:400], start=1):
                rows.append({"t": "add", "s": ln, "n": i})
            files.append({
                "path": rel_norm,
                "additions": len(rows),
                "deletions": 0,
                "rows": rows,
                "untracked": True,
            })
    return files


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

MIME_OVERRIDES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "Monstar/0.2"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    # ---- response helpers ----
    def _json(self, obj, status=200):
        body = json.dumps(obj, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, message, status=400):
        self._json({"error": message}, status)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0:
            return {}
        if length > MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    def _auth_ok(self):
        return self.headers.get("X-Monstar-Token") == TOKEN

    # ---- GET ----
    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)

        if path.startswith("/api/"):
            if not self._auth_ok():
                return self._error("unauthorized", 401)
            return self._api_get(path, query)

        if path in ("/", "/index.html"):
            return self._serve_index()
        return self._serve_static(path)

    def _serve_index(self):
        try:
            with open(os.path.join(UI_DIR, "index.html"), "r", encoding="utf-8") as f:
                html = f.read()
        except OSError:
            return self._error("ui/index.html not found", 500)
        html = html.replace(
            '<meta name="monstar-token" content="">',
            '<meta name="monstar-token" content="%s">' % TOKEN,
        )
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_static(self, path):
        rel = path.lstrip("/")
        full = os.path.realpath(os.path.join(UI_DIR, rel))
        if not (full == UI_DIR or full.startswith(UI_DIR + os.sep)):
            return self._error("not found", 404)
        if not os.path.isfile(full):
            return self._error("not found", 404)
        ext = os.path.splitext(full)[1].lower()
        ctype = MIME_OVERRIDES.get(ext) or mimetypes.guess_type(full)[0] or "application/octet-stream"
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            return self._error("not found", 404)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _api_get(self, path, query):
        if path == "/api/config":
            return self._json(config_payload())

        if path == "/api/sessions":
            rows = db_list_sessions()
            return self._json({"sessions": [session_summary(r) for r in rows]})

        m = re.match(r"^/api/sessions/([A-Za-z0-9_-]+)/stream$", path)
        if m:
            return self._sse_stream(m.group(1), query)

        m = re.match(r"^/api/sessions/([A-Za-z0-9_-]+)$", path)
        if m:
            sid = m.group(1)
            row = db_get_session(sid)
            if not row:
                return self._error("session not found", 404)
            rt = get_runtime(sid)
            try:
                messages = json.loads(row.get("messages") or "[]")
            except (TypeError, json.JSONDecodeError):
                messages = []
            snap = rt.snapshot_state() if rt else {"running": False, "eventCount": 0, "pendingApproval": None}
            return self._json({
                "session": {
                    "id": row["id"],
                    "title": row["title"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "messages": messages,
                    "running": snap["running"],
                    "event_count": snap["eventCount"],
                    "pending_approval": snap["pendingApproval"],
                }
            })

        if path == "/api/tree":
            return self._json({"entries": build_tree(), "workspace": WORKSPACE})

        if path == "/api/file":
            rel = (query.get("path") or [""])[0]
            if not rel:
                return self._error("missing path")
            full, rel_norm = safe_workspace_path(rel)
            if not full:
                return self._error("path not allowed", 403)
            if not os.path.isfile(full):
                return self._error("file not found", 404)
            try:
                if os.path.getsize(full) > MAX_FILE_BYTES:
                    return self._error("file too large to display", 413)
                with open(full, "rb") as f:
                    raw = f.read()
                if b"\x00" in raw[:4096]:
                    return self._error("binary file", 415)
                return self._json({"path": rel_norm, "content": raw.decode("utf-8", errors="replace")})
            except OSError as e:
                return self._error(str(e), 500)

        if path == "/api/diff":
            return self._json({"files": compute_diff()})

        return self._error("not found", 404)

    def _sse_stream(self, sid, query):
        rt = get_runtime(sid)
        if not rt:
            return self._error("session not found", 404)
        try:
            after = int((query.get("after") or ["0"])[0])
        except ValueError:
            after = 0

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()

        sent = after
        last_ping = time.time()

        def write(chunk):
            self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()

        try:
            while True:
                with rt.cond:
                    while rt.seq <= sent and rt.running:
                        rt.cond.wait(timeout=0.5)
                        if time.time() - last_ping > 10:
                            break
                    new = [ev for ev in rt.events if ev["seq"] > sent]
                    running = rt.running

                if new:
                    for ev in new:
                        write("data: " + json.dumps(ev, default=str) + "\n\n")
                        sent = ev["seq"]
                    last_ping = time.time()
                    continue

                if not running:
                    break

                if time.time() - last_ping > 10:
                    write(": ping\n\n")
                    last_ping = time.time()
            write(": done\n\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    # ---- POST ----
    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        if not path.startswith("/api/"):
            return self._error("not found", 404)
        if not self._auth_ok():
            return self._error("unauthorized", 401)
        body = self._read_json()
        if body is None:
            return self._error("invalid JSON body", 400)

        if path == "/api/sessions":
            row = db_create_session()
            return self._json({"session": session_summary(row)}, 201)

        m = re.match(r"^/api/sessions/([A-Za-z0-9_-]+)/chat$", path)
        if m:
            sid = m.group(1)
            rt = get_runtime(sid)
            if not rt:
                return self._error("session not found", 404)
            text = str(body.get("text") or "").strip()
            if not text:
                return self._error("message text is required")
            if not rt.start_turn(text):
                return self._error("a turn is already running in this session", 409)
            return self._json({"ok": True})

        m = re.match(r"^/api/sessions/([A-Za-z0-9_-]+)/approve$", path)
        if m:
            sid = m.group(1)
            rt = get_runtime(sid)
            if not rt:
                return self._error("session not found", 404)
            ok = rt.decide_approval(str(body.get("id") or ""), bool(body.get("allow")), bool(body.get("remember")))
            if not ok:
                return self._error("no matching pending approval", 409)
            return self._json({"ok": True})

        m = re.match(r"^/api/sessions/([A-Za-z0-9_-]+)/cancel$", path)
        if m:
            sid = m.group(1)
            rt = get_runtime(sid)
            if not rt:
                return self._error("session not found", 404)
            return self._json({"ok": rt.cancel_turn()})

        if path == "/api/config":
            with CONFIG_LOCK:
                if "mode" in body:
                    mode = str(body.get("mode"))
                    if mode not in MODES:
                        return self._error("unknown mode", 400)
                    PERMS.mode = mode
                    CONFIG["mode"] = mode
                if "model" in body:
                    model = str(body.get("model") or "").strip()
                    if not model:
                        return self._error("model name is required", 400)
                    CONFIG["model"] = model
                    with RUNTIMES_LOCK:
                        for rt in RUNTIMES.values():
                            try:
                                rt.agent.llm.model = model
                            except Exception:
                                pass
            return self._json(config_payload())

        return self._error("not found", 404)

    # ---- DELETE ----
    def do_DELETE(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        if not path.startswith("/api/"):
            return self._error("not found", 404)
        if not self._auth_ok():
            return self._error("unauthorized", 401)
        m = re.match(r"^/api/sessions/([A-Za-z0-9_-]+)$", path)
        if m:
            sid = m.group(1)
            with RUNTIMES_LOCK:
                rt = RUNTIMES.get(sid)
                if rt and rt.running:
                    return self._error("session is running; cancel first", 409)
                RUNTIMES.pop(sid, None)
            db_delete_session(sid)
            return self._json({"ok": True})
        return self._error("not found", 404)


def main():
    port = 8123
    for arg in sys.argv[1:]:
        if arg.isdigit():
            port = int(arg)
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print("Monstar server: http://127.0.0.1:%d" % port)
    print("workspace: %s" % WORKSPACE)
    print("model: %s | mode: %s" % (CONFIG["model"], CONFIG["mode"]))
    print("api token required on /api/* (injected into the page)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
