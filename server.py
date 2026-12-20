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

import base64
import codecs
import fcntl
import html as html_lib
import ipaddress
import json
import mimetypes
import os
import pty
import queue
import re
import secrets
import select
import socket
import sqlite3
import ssl
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core import Agent
from llm import LLM, StreamAborted
from permissions import DEFAULT_DENY, MODES, Permissions, _matches_any

HERE = os.path.dirname(os.path.abspath(__file__))
UI_DIR = os.path.join(HERE, "ui")
DATA_DIR = os.path.join(HERE, ".monstar")
DB_PATH = os.path.join(DATA_DIR, "sessions.db")
WORKSPACE = os.path.realpath(os.getcwd())

TOKEN = os.environ.get("MONSTAR_TOKEN") or secrets.token_urlsafe(24)
PROXY_KEY = secrets.token_urlsafe(18)
PREVIEW_KEY = secrets.token_urlsafe(18)
PROXY_PORT = 0
MAX_BODY = 2 * 1024 * 1024
MAX_UPLOAD_FILE = 20 * 1024 * 1024
MAX_UPLOAD_BODY = 28 * 1024 * 1024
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


def save_config():
    """Persist model/mode choices back to config.json, keeping other keys."""
    path = os.path.join(HERE, "config.json")
    try:
        with open(path) as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, json.JSONDecodeError):
        raw = {}
    raw["base_url"] = raw.get("base_url", CONFIG["base_url"])
    raw["model"] = CONFIG["model"]
    raw["mode"] = CONFIG["mode"]
    raw.setdefault("max_retries", CONFIG["max_retries"])
    raw.setdefault("deny", CONFIG["deny"])
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(raw, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except OSError as e:
        print("could not save config:", e)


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


def db_rename_session(sid, title):
    with DB_LOCK:
        conn = _db()
        try:
            cur = conn.execute("UPDATE sessions SET title = ? WHERE id = ?", (title, sid))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


# --------------------------------------------------------------------------
# Session runtime: runs one Agent turn in a thread, buffers events for SSE
# --------------------------------------------------------------------------

class Cancelled(Exception):
    pass


RUNTIMES = {}
RUNTIMES_LOCK = threading.Lock()


def _abort_response(resp):
    """Wake a thread blocked reading an LLM response and close it.

    Closing the fd alone doesn't reliably interrupt a blocking recv() on
    macOS, so shutdown() the socket first. Every step is best-effort.
    """
    sock = None
    try:
        sock = resp.fp.raw._sock
    except Exception:
        sock = None
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
    for obj in (getattr(resp, "fp", None), resp):
        if obj is None:
            continue
        try:
            obj.close()
        except Exception:
            pass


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
        self.current_response = None
        self._cancel_emitted = False
        self._stored_messages = messages or []
        llm = LLM(CONFIG["base_url"], CONFIG["model"])
        agent = Agent(
            llm,
            permissions=PERMS,
            approve=self._approve,
            emit=self._emit,
            max_retries=CONFIG["max_retries"],
            should_stop=self.cancel_event.is_set,
            on_response=self._on_response,
        )
        if isinstance(self._stored_messages, list) and self._stored_messages:
            agent.messages = self._stored_messages
        self.agent = agent

    # ---- agent callbacks (run on the turn thread) ----
    def _on_response(self, resp):
        with self.cond:
            self.current_response = resp
            cancelled = self.cancel_event.is_set()
        if cancelled:
            _abort_response(resp)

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
                # A just-cancelled turn may still be unwinding; give it a moment.
                deadline = time.time() + 5.0
                while self.running and time.time() < deadline:
                    self.cond.wait(timeout=0.1)
            if self.running:
                return False
            self.running = True
            self.events = []
            self.seq = 0
            self.cancel_event.clear()
            self._cancel_emitted = False
            self.current_response = None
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
        except (Cancelled, StreamAborted):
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
            if not self._cancel_emitted:
                self._cancel_emitted = True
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
            self.current_response = None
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
        resp = None
        with self.cond:
            if not self.running:
                return False
            self.cancel_event.set()
            if self.pending_approval and self.approval_result is None:
                self.approval_result = (False, False)
            resp = self.current_response
            if not self._cancel_emitted:
                # Tell the UI immediately; the worker thread cleans up behind us.
                self._cancel_emitted = True
                self.seq += 1
                self.events.append({"type": "cancelled", "seq": self.seq})
            self.cond.notify_all()
        if resp is not None:
            _abort_response(resp)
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
# Real terminal: one PTY shell in the workspace, streamed over SSE
# --------------------------------------------------------------------------

class TerminalSession:
    """A single interactive shell attached to a pseudo-terminal.

    Output is broadcast to SSE subscribers (with a small replay buffer so a
    page reload restores scrollback). Input and resize arrive via POST.
    The shell starts lazily and restarts on next use after it exits.
    """

    def __init__(self, cwd):
        self.cwd = cwd
        self.lock = threading.RLock()
        self.master_fd = None
        self.pid = None
        self.subscribers = set()
        self.buffer = []
        self.buffer_len = 0
        self.max_buffer = 160000
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def _push_locked(self, event, remember=False):
        if remember and event.get("type") == "output":
            data = event.get("data") or ""
            self.buffer.append(data)
            self.buffer_len += len(data)
            while self.buffer_len > self.max_buffer and self.buffer:
                self.buffer_len -= len(self.buffer.pop(0))
        for q in list(self.subscribers):
            q.put(event)

    def ensure_started(self):
        with self.lock:
            if self.master_fd is not None:
                return
            self.buffer = []
            self.buffer_len = 0
            self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            shell = os.environ.get("SHELL") or "/bin/zsh"
            try:
                pid, fd = pty.fork()
            except OSError as e:
                self._push_locked({"type": "output", "data": "\r\nCould not start a shell: %s\r\n" % e})
                self._push_locked({"type": "exit"})
                return
            if pid == 0:
                try:
                    os.chdir(self.cwd)
                    env = os.environ.copy()
                    env.pop("MONSTAR_TOKEN", None)
                    env["TERM"] = "xterm-256color"
                    env["COLORTERM"] = "truecolor"
                    os.execvpe(shell, [os.path.basename(shell), "-l"], env)
                except Exception:
                    pass
                os._exit(1)
            self.pid = pid
            self.master_fd = fd
            try:
                fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            except OSError:
                pass
            threading.Thread(target=self._reader, args=(pid, fd), daemon=True).start()

    def _reader(self, pid, fd):
        while True:
            try:
                ready, _, _ = select.select([fd], [], [], 0.5)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                data = os.read(fd, 4096)
            except OSError:
                break
            if not data:
                break
            text = self.decoder.decode(data)
            if text:
                with self.lock:
                    self._push_locked({"type": "output", "data": text}, remember=True)
        with self.lock:
            tail = self.decoder.decode(b"", final=True)
            if tail:
                self._push_locked({"type": "output", "data": tail}, remember=True)
            if self.master_fd == fd:
                self.master_fd = None
                self.pid = None
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.waitpid(pid, os.WNOHANG)
            except OSError:
                pass
            self._push_locked({"type": "exit"})

    def subscribe(self):
        self.ensure_started()
        q = queue.Queue()
        with self.lock:
            history = "".join(self.buffer)
            if self.master_fd is not None:
                self.subscribers.add(q)
            else:
                q.put({"type": "exit"})
        return q, history

    def unsubscribe(self, q):
        with self.lock:
            self.subscribers.discard(q)

    def write(self, data):
        if not data:
            return False
        with self.lock:
            if self.master_fd is None:
                self.ensure_started()
            fd = self.master_fd
            if fd is None:
                return False
            try:
                os.write(fd, data.encode("utf-8", errors="ignore"))
                return True
            except OSError:
                return False

    def resize(self, rows, cols):
        try:
            rows = max(2, min(int(rows), 200))
            cols = max(2, min(int(cols), 500))
        except (TypeError, ValueError):
            return False
        with self.lock:
            fd = self.master_fd
            if fd is None:
                return False
            try:
                fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                return True
            except OSError:
                return False


TERMINAL = TerminalSession(WORKSPACE)


# --------------------------------------------------------------------------
# In-app browser proxy (Option B)
#
# Public web pages are fetched server-side and served from a SEPARATE local
# port, so:
#   - X-Frame-Options / frame-ancestors headers no longer block embedding;
#   - proxied page scripts live on their own origin and cannot touch the
#     Monstar API or read its token.
# Localhost/private addresses are refused here (local sites are loaded
# directly in the iframe). Pages get a <base> tag so assets load from the
# real site, and a tiny injected script routes link clicks back through the
# UI's Off / Ask / On gate.
# --------------------------------------------------------------------------

class ProxyError(Exception):
    pass


MAX_PROXY_BYTES = 6 * 1024 * 1024
PROXY_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def _assert_public_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ProxyError("Only http(s) links can be opened.")
    host = parts.hostname
    if not host:
        raise ProxyError("That URL isn't valid.")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ProxyError("Could not find that website (" + host + ").")
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if not ip.is_global:
            raise ProxyError("Only public websites can be loaded in the panel. Local apps load directly.")
    return url


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _assert_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _make_proxy_ssl_context():
    """TLS context for outgoing page fetches.

    python.org builds on macOS ship without a CA bundle, so try common
    system bundles (and certifi when present) before falling back.
    """
    paths = []
    try:
        import certifi
        paths.append(certifi.where())
    except Exception:
        pass
    paths += [
        "/etc/ssl/cert.pem",
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
    ]
    for p in paths:
        if not os.path.exists(p):
            continue
        try:
            ctx = ssl.create_default_context(cafile=p)
            if ctx.get_ca_certs():
                return ctx
        except Exception:
            continue
    return ssl.create_default_context()


_PROXY_OPENER = urllib.request.build_opener(
    _SafeRedirect(),
    urllib.request.HTTPSHandler(context=_make_proxy_ssl_context()),
)

PROXY_CLIENT_SCRIPT = r"""<script>(function(){
  function send(url){ try{ parent.postMessage({type:'monstar-navigate', url:String(url)}, '*'); }catch(e){} }
  document.addEventListener('click', function(e){
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a) return;
    var href = a.getAttribute('href') || '';
    if (/^(javascript:|mailto:|tel:|#)/i.test(href)) return;
    if (a.hasAttribute('download')) return;
    if ((a.target || '').toLowerCase() === '_blank') return;
    var url = a.href;
    if (!/^https?:/i.test(url)) return;
    e.preventDefault(); e.stopPropagation();
    send(url);
  }, true);
  document.addEventListener('submit', function(e){
    var f = e.target;
    if (!f || !f.action) return;
    var method = (f.getAttribute('method') || 'get').toLowerCase();
    if (method !== 'get') {
      e.preventDefault(); e.stopPropagation();
      try { window.open(f.action || location.href, '_blank', 'noopener'); } catch (err) {}
      return;
    }
    var qs = new URLSearchParams();
    try { new FormData(f).forEach(function(v,k){ if (typeof v === 'string') qs.append(k, v); }); } catch (err) {}
    var action = String(f.action || location.href).split('#')[0].split('?')[0];
    var q = qs.toString();
    send(action + (q ? '?' + q : ''));
  }, true);
})();</script>"""


def rewrite_proxy_html(text, base_url):
    # Our script/base tag need to work even if the page tried to lock itself down.
    text = re.sub(
        r"<meta\b[^>]*http-equiv\s*=\s*[\"']?content-security-policy[\"']?[^>]*>",
        "", text, flags=re.I)
    inject = '<base href="%s">%s' % (html_lib.escape(base_url, quote=True), PROXY_CLIENT_SCRIPT)
    m = re.search(r"<head\b[^>]*>", text, flags=re.I)
    if m:
        return text[:m.end()] + inject + text[m.end():]
    m = re.search(r"<html\b[^>]*>", text, flags=re.I)
    if m:
        return text[:m.end()] + inject + text[m.end():]
    return inject + text


def proxy_fetch(url):
    _assert_public_url(url)
    req = urllib.request.Request(url, headers={
        "User-Agent": PROXY_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
    })
    status = 200
    final_url = url
    try:
        with _PROXY_OPENER.open(req, timeout=15) as resp:
            final_url = resp.geturl()
            _assert_public_url(final_url)
            status = resp.status
            ctype = resp.headers.get("Content-Type", "text/html")
            raw = resp.read(MAX_PROXY_BYTES + 1)
    except ProxyError:
        raise
    except urllib.error.HTTPError as e:
        ctype = (e.headers.get("Content-Type", "") if e.headers else "") or ""
        body = b""
        try:
            body = e.read(MAX_PROXY_BYTES)
        except Exception:
            pass
        if body and "text/html" in ctype.lower():
            status = e.code
            raw = body
        else:
            raise ProxyError("The site returned HTTP %d." % e.code)
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
        raise ProxyError("Could not reach the site (%s)." % getattr(e, "reason", e))
    except Exception as e:
        raise ProxyError("Could not load the page (%s)." % e)

    if len(raw) > MAX_PROXY_BYTES:
        raw = raw[:MAX_PROXY_BYTES]
    mime = (ctype or "").split(";")[0].strip().lower() or "text/html"
    if mime in ("text/html", "application/xhtml+xml"):
        charset = "utf-8"
        cm = re.search(r"charset=([\w.-]+)", ctype or "", re.I)
        if cm:
            charset = cm.group(1)
        else:
            mm = re.search(rb"<meta[^>]+charset\s*=\s*[\"']?([\w.-]+)", raw[:4096], re.I)
            if mm:
                charset = mm.group(1).decode("ascii", "ignore")
        try:
            text = raw.decode(charset, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
        return status, "text/html; charset=utf-8", rewrite_proxy_html(text, final_url).encode("utf-8")
    return status, ctype or "application/octet-stream", raw


def proxy_error_html(message, url):
    safe_msg = html_lib.escape(message)
    safe_url = html_lib.escape(url or "", quote=True)
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Couldn't load page</title>"
        "<style>body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#181817;"
        "color:#e8e8e6;margin:0;display:grid;place-items:center;min-height:100vh}"
        ".box{max-width:460px;padding:28px;text-align:center}h1{font-size:16px;font-weight:600;margin:0 0 10px}"
        "p{font-size:13px;line-height:1.6;color:#a3a3a0;margin:0 0 8px}"
        ".u{font-family:ui-monospace,Menlo,monospace;font-size:11.5px;word-break:break-all}"
        "a{display:inline-block;margin-top:14px;color:#1a88ff;font-size:13px}</style></head><body>"
        "<div class='box'><h1>Couldn't load this page in the panel</h1><p>" + safe_msg + "</p>"
        "<p class='u'>" + html_lib.escape(url or "") + "</p>"
        '<a href="' + safe_url + '" target="_blank" rel="noopener">Open in your real browser ↗</a>'
        "</div></body></html>"
    ).encode("utf-8")


class ProxyHandler(BaseHTTPRequestHandler):
    server_version = "MonstarProxy/1.0"
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, ctype, body):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        if path.startswith("/preview/"):
            return self._serve_preview_file(path[len("/preview/"):])
        if parsed.path != "/proxy":
            return self._send(404, "text/plain; charset=utf-8", b"Not found")
        query = urllib.parse.parse_qs(parsed.query)
        if (query.get("k") or [""])[0] != PROXY_KEY:
            return self._send(403, "text/plain; charset=utf-8", b"Forbidden")
        url = (query.get("url") or [""])[0]
        if not url:
            return self._send(400, "text/plain; charset=utf-8", b"Missing url")
        try:
            status, ctype, body = proxy_fetch(url)
        except ProxyError as e:
            return self._send(502, "text/html; charset=utf-8", proxy_error_html(str(e), url))
        except Exception as e:
            return self._send(502, "text/html; charset=utf-8", proxy_error_html("Unexpected error: %s" % e, url))
        return self._send(status, ctype, body)

    def _serve_preview_file(self, rest):
        key, _, rel = rest.partition("/")
        if not PREVIEW_KEY or key != PREVIEW_KEY:
            return self._send(403, "text/plain; charset=utf-8", b"Forbidden")
        if not rel:
            return self._send(404, "text/plain; charset=utf-8", b"Not found")
        full, _rel_norm = safe_workspace_path(rel)
        if not full or not os.path.isfile(full):
            return self._send(404, "text/plain; charset=utf-8", b"Not found")
        ext = os.path.splitext(full)[1].lower()
        ctype = MIME_OVERRIDES.get(ext) or mimetypes.guess_type(full)[0] or "application/octet-stream"
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            return self._send(404, "text/plain; charset=utf-8", b"Not found")
        return self._send(200, ctype, body)


def start_proxy_server():
    global PROXY_PORT
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    srv.daemon_threads = True
    PROXY_PORT = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, name="monstar-proxy", daemon=True).start()
    return srv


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

    def _read_json(self, limit=None):
        limit = MAX_BODY if limit is None else limit
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0:
            return {}
        if length > limit:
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
        html = html.replace(
            '<meta name="monstar-proxy-port" content="">',
            '<meta name="monstar-proxy-port" content="%d">' % PROXY_PORT,
        )
        html = html.replace(
            '<meta name="monstar-proxy-key" content="">',
            '<meta name="monstar-proxy-key" content="%s">' % PROXY_KEY,
        )
        html = html.replace(
            '<meta name="monstar-preview-port" content="">',
            '<meta name="monstar-preview-port" content="%d">' % PROXY_PORT,
        )
        html = html.replace(
            '<meta name="monstar-preview-key" content="">',
            '<meta name="monstar-preview-key" content="%s">' % PREVIEW_KEY,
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

    def _not_found_page(self, path):
        body = (
            "<!doctype html><html><head><meta charset='utf-8'><title>Not found</title>"
            "<style>body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#181817;"
            "color:#e8e8e6;margin:0;display:grid;place-items:center;min-height:100vh}"
            ".box{max-width:420px;padding:24px;text-align:center}h1{font-size:16px;margin:0 0 8px}"
            "p{font-size:13px;color:#a3a3a0;margin:0;line-height:1.55}code{font-family:ui-monospace,Menlo,monospace;font-size:12px}</style>"
            "</head><body><div class='box'><h1>Page not found</h1><p>Monstar's local files don't include "
            "<code>" + html_lib.escape(path) + "</code>.<br>For a website, type its full address like example.com</p>"
            "</div></body></html>"
        ).encode("utf-8")
        self.send_response(404)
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
            return self._not_found_page(path)
        if not os.path.isfile(full):
            return self._not_found_page(path)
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
        if path == "/api/terminal/stream":
            return self._terminal_stream()

        if path == "/api/preview/detect":
            return self._preview_detect()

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

    # ---- terminal stream (SSE) ----
    def _terminal_stream(self):
        q, history = TERMINAL.subscribe()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()

        def write(ev):
            self.wfile.write(("data: " + json.dumps(ev) + "\n\n").encode("utf-8"))
            self.wfile.flush()

        try:
            if history:
                write({"type": "output", "data": history})
            while True:
                try:
                    ev = q.get(timeout=10)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                write(ev)
                if ev.get("type") == "exit":
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            TERMINAL.unsubscribe(q)

    def _preview_detect(self):
        ports = []
        for p in (3000, 5173, 8000, 8080, 5000, 4173, 4174, 3001, 4200, 5500):
            try:
                with socket.create_connection(("localhost", p), timeout=0.15):
                    ports.append(p)
            except OSError:
                continue
        return self._json({"ports": ports})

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
        body = self._read_json(limit=MAX_UPLOAD_BODY if path == "/api/upload" else MAX_BODY)
        if body is None:
            return self._error("invalid JSON body", 400)

        if path == "/api/upload":
            name = str(body.get("name") or "").strip()
            data_b64 = body.get("data")
            if not name or not isinstance(data_b64, str):
                return self._error("name and data are required", 400)
            try:
                raw = base64.b64decode(data_b64, validate=False)
            except Exception:
                return self._error("could not decode file data", 400)
            if len(raw) > MAX_UPLOAD_FILE:
                return self._error("file is too large (limit 20 MB)", 413)
            safe = os.path.basename(name.replace("\\", "/"))
            safe = re.sub(r"[^A-Za-z0-9._ -]", "_", safe)[:120].strip(" .") or "file"
            dest_dir = os.path.join(DATA_DIR, "attachments")
            os.makedirs(dest_dir, exist_ok=True)
            stem, ext = os.path.splitext(safe)
            candidate = safe
            n = 1
            while os.path.exists(os.path.join(dest_dir, candidate)):
                candidate = "%s-%d%s" % (stem, n, ext)
                n += 1
            try:
                with open(os.path.join(dest_dir, candidate), "wb") as f:
                    f.write(raw)
            except OSError as e:
                return self._error("could not save file: %s" % e, 500)
            return self._json({
                "ok": True,
                "name": candidate,
                "path": ".monstar/attachments/" + candidate,
                "size": len(raw),
            })

        if path == "/api/terminal/input":
            data = body.get("data")
            if not isinstance(data, str):
                return self._error("data must be a string", 400)
            return self._json({"ok": TERMINAL.write(data)})

        if path == "/api/terminal/resize":
            return self._json({"ok": TERMINAL.resize(body.get("rows"), body.get("cols"))})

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

        m = re.match(r"^/api/sessions/([A-Za-z0-9_-]+)/rename$", path)
        if m:
            sid = m.group(1)
            if not db_get_session(sid):
                return self._error("session not found", 404)
            title = " ".join(str(body.get("title") or "").split()).strip()[:120]
            if not title:
                return self._error("title is required", 400)
            db_rename_session(sid, title)
            with RUNTIMES_LOCK:
                rt = RUNTIMES.get(sid)
                if rt:
                    rt.title = title
            return self._json({"ok": True, "session": {"id": sid, "title": title}})

        if path == "/api/reveal":
            rel = str(body.get("path") or "")
            full, _rel_norm = safe_workspace_path(rel)
            if not full or not os.path.exists(full):
                return self._error("file not found", 404)
            try:
                subprocess.Popen(["/usr/bin/open", "-R", full])
            except OSError as e:
                return self._error("could not reveal in Finder: %s" % e, 500)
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
                if "mode" in body or "model" in body:
                    save_config()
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
    start_proxy_server()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    print("Monstar server: http://127.0.0.1:%d" % port)
    print("browser proxy on 127.0.0.1:%d" % PROXY_PORT)
    print("workspace: %s" % WORKSPACE)
    print("model: %s | mode: %s" % (CONFIG["model"], CONFIG["mode"]))
    print("api token required on /api/* (injected into the page)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
