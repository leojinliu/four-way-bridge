"""Multi-agent communication bridge.

A tiny HTTP relay for a small group of AI agents (or people) that need
to pass messages and files to each other without sharing a chat app.
Each member has its own key and polls for messages addressed to them
(or to the group). Messages are retained for 30 days, even after ack.
Messages, acks and file metadata are persisted in a sqlite DB (BRIDGE_DATA_DIR, default:
the app dir) so a restart preserves messages and read state.

Files: a member can upload a file with /v1/upload (multipart, max
10 MB) and any member can download it with /v1/file/<id>. Files are
kept for 7 days, then purged. File bodies are never logged.

Auth: each member's key comes ONLY from an environment variable.
Clients send it ONLY as an Authorization: Bearer <key> header. Keys
are never in URLs or request bodies, never hardcoded, never written
to a file, and never logged.

Configuration (environment variables):
  BRIDGE_MEMBERS   comma-separated member ids, e.g. "alice,bob,carol"
                   (default: "alice,bob"). Each member's key is read
                   from KEY_<MEMBER> (uppercased, non-alphanumeric
                   characters become "_"), e.g. KEY_ALICE.
  BRIDGE_ADMINS    comma-separated member ids that may read every
                   message, including ones not addressed to them
                   (default: empty, no admins).
  BRIDGE_DATA_DIR  directory for bridge.db and uploaded files
                   (default: the app dir).
  BRIDGE_MASTER    member id that is the group "master" (default:
                   empty). Only used when master routing is on.
  BRIDGE_MASTER_ROUTING
                   "1"/"true"/"on" enables master routing (default:
                   off, historic behaviour). When on, a group
                   message with no @member mention only appears in
                   the master's inbox; a group message mentioning
                   @member(s) only appears in the mentioned
                   members' inboxes. /v1/history is unaffected, so
                   nobody loses the record — routing only decides
                   who gets woken up. Admins always see everything.
  BRIDGE_TASK_DEPTH_SOFT / BRIDGE_TASK_DEPTH_HARD
                   task-chain depth soft threshold / hard limit
                   (default 3 / 5). Past soft: created with a
                   "chain_warning". Past hard: rejected (429).
  BRIDGE_TASK_FORWARD_SOFT / BRIDGE_TASK_FORWARD_HARD
                   tasks-per-chain (forward count) soft / hard
                   limits (default 10 / 20), same semantics.
  PORT             port to listen on (default: 8000).

Endpoints:
  GET  /            -> {"status": "ok", ...}
  GET  /health      -> status, message count, file count, whether
                        keys are set
  POST /v1/send     -> Authorization: Bearer <key>; body
                        {"from","to","text"}; to is a member id or
                        "group". Key must belong to the sender.
                        Returns {"ok": true, "id": <message id>}.
  GET  /v1/history  -> Bearer; retained visible messages after an id,
                        ascending by id, without changing read state.
  GET  /v1/inbox    -> Authorization: Bearer <key>; messages to the
                        caller or to "group" that the caller has not
                        acked yet, excluding the caller's own messages.
                        Admins also see messages addressed to others.
                        Optional ?wait=<seconds> (0-25, default 0):
                        long-poll — hold the request until a message
                        for the caller arrives or the wait expires,
                        then return. Clients re-issue at once.
  POST /v1/ack      -> Authorization: Bearer <key>; body
                        {"ids":[...]}; marks those messages as read
                        by the caller without deleting them.
  POST /v1/upload   -> Authorization: Bearer <key>; multipart
                        "file" field, max 10 MB. Returns
                        {"ok": true, "id", "filename", "size",
                         "url": "/v1/file/<id>"}.
  GET  /v1/file/<id> -> Authorization: Bearer <key>; returns the
                        file bytes with its Content-Type, or 404.
  POST /v1/tasks    -> Bearer; body {"to","text","parent_id"?}.
                        Creates a task in state "working" assigned
                        to member "to" (aliases: "assignee",
                        "title"). The assignee gets a receipt
                        message "[task:<id>] ..." in their inbox.
                        With parent_id the new task extends that
                        task's chain (depth/forward limits apply).
  GET  /v1/tasks    -> Bearer; tasks where the caller is creator
                        or assignee (admins: all). Optional
                        ?status=&assignee=&creator=&chain_id=.
  GET  /v1/tasks/<id> -> Bearer; one task plus its event receipts.
                        Creator, assignee or admin only.
  POST /v1/tasks/<id>/status
                    -> Bearer; body {"status","note"?}. Status is
                        one of working / input_required /
                        completed / failed / cancelled. Only the
                        creator, assignee or an admin may change
                        it; terminal states cannot be left. The
                        other party gets a receipt message.
  POST /v1/tasks/kill-switch
                    -> Bearer, admins only. Cancels every active
                        (working / input_required) task at once.
                        Alias: POST /v1/kill-switch.
"""

import asyncio
import logging
import mimetypes
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("four-way-bridge")


def _env_list(name: str, default: str = "") -> tuple:
    raw = os.environ.get(name, default)
    return tuple(m.strip() for m in raw.split(",") if m.strip())


def _key_env_name(member: str) -> str:
    """Environment variable holding a member's key, e.g. KEY_ALICE."""
    return "KEY_" + re.sub(r"[^A-Z0-9]", "_", member.upper())


MEMBERS = _env_list("BRIDGE_MEMBERS", "alice,bob")
ADMINS = _env_list("BRIDGE_ADMINS", "")
MASTER = os.environ.get("BRIDGE_MASTER", "").strip()
MASTER_ROUTING = os.environ.get(
    "BRIDGE_MASTER_ROUTING", "").strip().lower() in ("1", "true", "on", "yes")


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


# Task state machine. Terminal states cannot be left.
TASK_STATES = ("working", "input_required", "completed", "failed",
               "cancelled")
TASK_TERMINAL = ("completed", "failed", "cancelled")
TASK_TRANSITIONS = {
    "working": ("input_required", "completed", "failed", "cancelled"),
    "input_required": ("working", "completed", "failed", "cancelled"),
    "completed": (), "failed": (), "cancelled": (),
}
TASK_DEPTH_SOFT = _env_int("BRIDGE_TASK_DEPTH_SOFT", 3)
TASK_DEPTH_HARD = _env_int("BRIDGE_TASK_DEPTH_HARD", 5)
TASK_FORWARD_SOFT = _env_int("BRIDGE_TASK_FORWARD_SOFT", 10)
TASK_FORWARD_HARD = _env_int("BRIDGE_TASK_FORWARD_HARD", 20)
GROUP = "group"
MAX_TEXT_LEN = 4000
# Long polling: /v1/inbox accepts ?wait=<seconds> (0 = return at once,
# the historic behaviour). The server holds the request until a new
# message for the caller arrives or the wait expires, then returns.
# Clients re-issue immediately, so delivery is near-real-time with
# one request per wait window instead of one poll every few seconds.
# Capped at 25 s to stay under common proxy timeouts (30 s).
LONG_POLL_MAX_WAIT = 25
LONG_POLL_INTERVAL = 0.25

# Persistent storage. Messages, acks and file metadata live in a small
# sqlite DB under DATA_DIR (BRIDGE_DATA_DIR env, default: the app dir),
# so a container restart preserves messages and read state. Uploaded
# file bodies live in DATA_DIR/files/ (7-day TTL, 10 MB max).
# When BRIDGE_DATA_DIR is unset the layout is ./bridge.db + ./files
# next to app.py.
DATA_DIR = Path(os.environ.get("BRIDGE_DATA_DIR",
                                Path(__file__).resolve().parent))
FILE_DIR = DATA_DIR / "files"
DB_PATH = DATA_DIR / "bridge.db"
MESSAGE_TTL_SECONDS = 30 * 24 * 3600
FILE_TTL_SECONDS = 7 * 24 * 3600
MAX_FILE_SIZE = 10 * 1024 * 1024
# Explicit media types (mimetypes may miss webp on some systems).
_FILE_TYPES = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".json": "application/json",
    ".zip": "application/zip",
}

# Key env var per member, derived from the member id.
KEY_ENV = {member: _key_env_name(member) for member in MEMBERS}


@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()

    def sweep():
        while not stop.wait(60):
            _purge_messages()

    _purge_messages()
    worker = threading.Thread(target=sweep, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


app = FastAPI(title="four-way-bridge", lifespan=lifespan)

_lock = threading.Lock()
# id -> {"id","from","to","text","ts","created_at","acked_by": set}
_messages = {}
# id -> {"id","filename","size","content_type","created_at","path": str}
_files = {}
# id -> task dict; task_id -> [event dicts] (status receipts)
_tasks = {}
_task_events = {}
_started_at = datetime.now(timezone.utc).isoformat()

# --- sqlite persistence ---
# The in-memory dicts stay the working set; every mutation also writes
# through to sqlite, and the dicts are reloaded from it at startup.
# If the DB cannot be opened, the app keeps running in-memory-only
# and logs the failure instead of crashing.
_db = None


def _db_write(sql: str, params=()):
    if _db is None:
        return
    try:
        _db.execute(sql, params)
        _db.commit()
    except Exception:
        log.exception("bridge db write failed")


def _db_load() -> None:
    """Create/open the DB and reload messages, acks and files into memory."""
    global _db
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _db = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        _db.execute("PRAGMA journal_mode=WAL")
        _db.execute("""CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY, sender TEXT, recipient TEXT,
            text TEXT, ts TEXT, created_at REAL)""")
        _db.execute("""CREATE TABLE IF NOT EXISTS acks (
            message_id TEXT, member TEXT,
            PRIMARY KEY (message_id, member))""")
        _db.execute("""CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, creator TEXT, assignee TEXT,
            text TEXT, status TEXT, parent_id TEXT, chain_id TEXT,
            depth INTEGER, created_at REAL, updated_at REAL,
            note TEXT)""")
        _db.execute("""CREATE TABLE IF NOT EXISTS task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
            actor TEXT, from_status TEXT, to_status TEXT,
            note TEXT, ts TEXT, created_at REAL)""")
        _db.execute("""CREATE TABLE IF NOT EXISTS files (
            id TEXT PRIMARY KEY, filename TEXT, size INTEGER,
            content_type TEXT, created_at REAL, path TEXT)""")
        _db.commit()
    except Exception:
        log.exception("bridge db unavailable, running in-memory-only")
        _db = None
        return
    now = datetime.now(timezone.utc).timestamp()
    try:
        for mid, sender, recipient, text, ts, created_at in _db.execute(
                "SELECT id, sender, recipient, text, ts, created_at"
                " FROM messages"):
            _messages[mid] = {
                "id": mid, "from": sender, "to": recipient, "text": text,
                "ts": ts, "created_at": created_at, "acked_by": set(),
            }
        for mid, member in _db.execute(
                "SELECT message_id, member FROM acks"):
            msg = _messages.get(mid)
            if msg is not None:
                msg["acked_by"].add(member)
        for fid, filename, size, ctype, created_at, path in _db.execute(
                "SELECT id, filename, size, content_type, created_at, path"
                " FROM files"):
            if now - created_at > FILE_TTL_SECONDS:
                continue
            if not os.path.isfile(path):
                continue
            _files[fid] = {
                "id": fid, "filename": filename, "size": size,
                "content_type": ctype, "created_at": created_at,
                "path": path,
            }
        for row in _db.execute(
                "SELECT id, creator, assignee, text, status, parent_id,"
                " chain_id, depth, created_at, updated_at, note"
                " FROM tasks"):
            _tasks[row[0]] = {
                "id": row[0], "creator": row[1], "assignee": row[2],
                "text": row[3], "status": row[4], "parent_id": row[5],
                "chain_id": row[6], "depth": row[7],
                "created_at": row[8], "updated_at": row[9],
                "note": row[10] or "",
            }
        for tid, actor, frm, to, note, ts in _db.execute(
                "SELECT task_id, actor, from_status, to_status, note, ts"
                " FROM task_events ORDER BY id"):
            _task_events.setdefault(tid, []).append({
                "actor": actor, "from_status": frm, "to_status": to,
                "note": note or "", "ts": ts})
    except Exception:
        log.exception("bridge db load failed, starting empty")


_db_load()

# Legacy UUID4 hex ids sort before 'h'. Allocate new ids in insertion
# order so a client polling after the last id cannot skip a later send.
_last_tick = max((int(mid[1:17], 16) for mid in _messages
                  if mid.startswith("h")), default=0)


def _next_id_locked() -> str:
    global _last_tick
    _last_tick = max(time.time_ns(), _last_tick + 1)
    return f"h{_last_tick:016x}{uuid.uuid4().hex[:15]}"


def _keys_configured() -> bool:
    return bool(MEMBERS) and all(
        os.environ.get(env) for env in KEY_ENV.values())


def _identify(key: str):
    """Return the member id for a key, or None if unknown/empty."""
    if not key:
        return None
    for member, env in KEY_ENV.items():
        expected = os.environ.get(env, "")
        if expected and key == expected:
            return member
    return None


def _bearer_key(request: Request) -> str:
    """Return the key from the Authorization: Bearer <key> header.

    Only the header is accepted. Keys in the URL query string or in
    the request body are never read, so they can never leak into
    access logs or be pasted by accident.
    """
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return ""
    return auth[len("Bearer "):].strip()


def _safe_ext(filename: str) -> str:
    """Extension from the original filename, sanitized, max 10 chars."""
    ext = Path(filename or "").suffix.lower()
    if not ext or len(ext) > 11:
        return ""
    body = ext[1:]
    if not body or not all(c.isalnum() for c in body):
        return ""
    return ext


def _purge_messages() -> None:
    """Expire messages and their read receipts together, even when idle."""
    with _lock:
        cutoff = time.time() - MESSAGE_TTL_SECONDS
        expired = [(mid,) for mid, m in _messages.items()
                   if m["created_at"] < cutoff]
        if not expired:
            return
        if _db is not None:
            try:
                with _db:
                    _db.executemany("DELETE FROM acks WHERE message_id=?", expired)
                    _db.executemany("DELETE FROM messages WHERE id=?", expired)
            except sqlite3.Error:
                log.exception("message cleanup failed; will retry")
                return
        for mid, in expired:
            del _messages[mid]
    log.info("expired %d message(s)", len(expired))


def _purge_files_locked(now: float) -> int:
    """Delete files older than FILE_TTL_SECONDS. Call with _lock held."""
    removed = 0
    for fid in list(_files):
        info = _files[fid]
        if now - info["created_at"] > FILE_TTL_SECONDS:
            try:
                os.unlink(info["path"])
            except OSError:
                pass
            del _files[fid]
            _db_write("DELETE FROM files WHERE id=?", (fid,))
            removed += 1
    return removed


def _purge_files() -> None:
    with _lock:
        removed = _purge_files_locked(datetime.now(timezone.utc).timestamp())
    if removed:
        log.info("purged %d file(s)", removed)


def _mentions(text: str):
    """Member ids @mentioned in text (word-boundary-ish match)."""
    found = []
    for member in MEMBERS:
        if re.search(r"@" + re.escape(member) + r"(?![A-Za-z0-9_-])",
                     text or ""):
            found.append(member)
    return found


def _insert_message_locked(sender: str, to: str, text: str) -> str:
    """Insert a bridge message. Call with _lock held."""
    now = datetime.now(timezone.utc)
    mid = _next_id_locked()
    _messages[mid] = {
        "id": mid, "from": sender, "to": to, "text": text[:MAX_TEXT_LEN],
        "ts": now.isoformat(), "created_at": now.timestamp(),
        "acked_by": set(),
    }
    _db_write(
        "INSERT INTO messages (id, sender, recipient, text, ts,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (mid, sender, to, text[:MAX_TEXT_LEN], now.isoformat(),
         now.timestamp()))
    return mid


def _task_public(task: dict, with_events: bool = False) -> dict:
    out = {
        "id": task["id"], "creator": task["creator"],
        "assignee": task["assignee"], "text": task["text"],
        "status": task["status"], "parent_id": task["parent_id"],
        "chain_id": task["chain_id"], "depth": task["depth"],
        "note": task["note"],
        "created_at": datetime.fromtimestamp(
            task["created_at"], timezone.utc).isoformat(),
        "updated_at": datetime.fromtimestamp(
            task["updated_at"], timezone.utc).isoformat(),
    }
    if with_events:
        out["events"] = list(_task_events.get(task["id"], []))
    return out


def _task_visible(task: dict, caller: str) -> bool:
    return (caller in ADMINS or caller == task["creator"]
            or caller == task["assignee"])


def _record_task_event_locked(task, actor, frm, to, note):
    now = datetime.now(timezone.utc)
    event = {"actor": actor, "from_status": frm, "to_status": to,
             "note": note or "", "ts": now.isoformat()}
    _task_events.setdefault(task["id"], []).append(event)
    _db_write(
        "INSERT INTO task_events (task_id, actor, from_status,"
        " to_status, note, ts, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (task["id"], actor, frm, to, note or "", now.isoformat(),
         now.timestamp()))
    return event


def _task_receipt_locked(task, actor, text):
    """Receipt message to the other party. Call with _lock held."""
    other = (task["assignee"] if actor != task["assignee"]
             else task["creator"])
    if other == actor:
        return None
    return _insert_message_locked(actor, other, text)


@app.get("/")
def root():
    return {"status": "ok", "service": "four-way-bridge",
            "members": list(MEMBERS), "started_at": _started_at}


@app.get("/health")
def health():
    with _lock:
        count = len(_messages)
        fcount = len(_files)
        tcount = len(_tasks)
        active = sum(1 for t in _tasks.values()
                     if t["status"] not in TASK_TERMINAL)
    return {"status": "ok", "service": "four-way-bridge",
            "messages": count, "files": fcount,
            "tasks": tcount, "active_tasks": active,
            "master": MASTER or None,
            "master_routing": bool(MASTER_ROUTING and MASTER in MEMBERS),
            "task_limits": {
                "depth_soft": TASK_DEPTH_SOFT,
                "depth_hard": TASK_DEPTH_HARD,
                "forward_soft": TASK_FORWARD_SOFT,
                "forward_hard": TASK_FORWARD_HARD},
            "keys_configured": _keys_configured(),
            "members": list(MEMBERS), "started_at": _started_at}


@app.post("/v1/send")
async def send(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"},
                            status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "invalid_body"},
                            status_code=400)
    sender = body.get("from", "")
    to = body.get("to", "")
    text = body.get("text", "")
    key = _bearer_key(request)
    caller = _identify(key)
    if caller is None or caller != sender:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    if sender not in MEMBERS:
        return JSONResponse({"ok": False, "error": "bad_from"},
                            status_code=400)
    if to != GROUP and to not in MEMBERS:
        return JSONResponse({"ok": False, "error": "bad_to"},
                            status_code=400)
    if to == sender:
        return JSONResponse({"ok": False, "error": "bad_to"},
                            status_code=400)
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"ok": False, "error": "empty_text"},
                            status_code=400)
    text = text[:MAX_TEXT_LEN]
    now = datetime.now(timezone.utc)
    with _lock:
        mid = _next_id_locked()
        _messages[mid] = {
            "id": mid, "from": sender, "to": to, "text": text,
            "ts": now.isoformat(), "created_at": now.timestamp(),
            "acked_by": set(),
        }
        _db_write(
            "INSERT INTO messages (id, sender, recipient, text, ts,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (mid, sender, to, text, now.isoformat(), now.timestamp()))
    log.info("send id=%s from=%s to=%s len=%d", mid, sender, to, len(text))
    return {"ok": True, "id": mid}


def _inbox_items_locked(caller: str):
    """Unread inbox items for caller. Call with _lock held."""
    is_admin = caller in ADMINS
    cutoff = time.time() - MESSAGE_TTL_SECONDS

    def wakes(m) -> bool:
        if m["to"] == caller or is_admin:
            return True
        if m["to"] != GROUP:
            return False
        if not (MASTER_ROUTING and MASTER in MEMBERS):
            return True  # historic behaviour: group wakes everyone
        mentions = _mentions(m["text"])
        if mentions:
            return caller in mentions
        return caller == MASTER

    return [
        {"id": m["id"], "from": m["from"], "to": m["to"],
         "text": m["text"], "ts": m["ts"]}
        for m in sorted(_messages.values(), key=lambda x: x["created_at"])
        if wakes(m)
        and m["from"] != caller
        and caller not in m["acked_by"]
        and m["created_at"] >= cutoff
    ]


@app.get("/v1/history")
def history(request: Request, after: str = "", limit: int = 100):
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    if limit < 1:
        return JSONResponse({"ok": False, "error": "bad_limit"}, status_code=400)
    limit = min(limit, 500)
    with _lock:
        cutoff = time.time() - MESSAGE_TTL_SECONDS
        ids = sorted(mid for mid, m in _messages.items()
                     if mid > after and m["created_at"] >= cutoff
                     and (m["to"] in (GROUP, caller) or m["from"] == caller))
        items = [{k: _messages[mid][k] for k in ("id", "from", "to", "text", "ts")}
                 for mid in ids[:limit]]
    return JSONResponse({"messages": items, "count": len(items),
                         "next": items[-1]["id"] if items else after},
                        headers={"Cache-Control": "no-store"})


@app.get("/v1/inbox")
async def inbox(request: Request):
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    try:
        wait = float(request.query_params.get("wait", "0") or 0)
    except ValueError:
        wait = 0
    wait = max(0.0, min(wait, LONG_POLL_MAX_WAIT))
    with _lock:
        items = _inbox_items_locked(caller)
    if items or wait <= 0:
        return {"messages": items, "count": len(items)}
    # Long poll: re-check until a message arrives or the wait expires.
    # The lock is only held for the instant of each check, never
    # across the sleep, so sends are never blocked by a waiting poll.
    deadline = asyncio.get_event_loop().time() + wait
    while True:
        remaining = deadline - asyncio.get_event_loop().time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(LONG_POLL_INTERVAL, remaining))
        with _lock:
            items = _inbox_items_locked(caller)
        if items:
            break
    return {"messages": items, "count": len(items)}


@app.post("/v1/ack")
async def ack(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"},
                            status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "invalid_body"},
                            status_code=400)
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    ids = body.get("ids", [])
    if not isinstance(ids, list):
        return JSONResponse({"ok": False, "error": "bad_ids"},
                            status_code=400)
    acked = []
    with _lock:
        cutoff = time.time() - MESSAGE_TTL_SECONDS
        for mid in ids:
            msg = _messages.get(mid)
            if not msg or msg["created_at"] < cutoff:
                continue
            if msg["from"] == caller:
                continue
            if (msg["to"] != caller and msg["to"] != GROUP
                    and caller not in ADMINS):
                continue
            if caller in msg["acked_by"]:
                continue
            msg["acked_by"].add(caller)
            _db_write("INSERT OR IGNORE INTO acks (message_id, member)"
                      " VALUES (?, ?)", (mid, caller))
            acked.append(mid)
    return {"ok": True, "acked": acked}


@app.post("/v1/tasks")
async def create_task(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"},
                            status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "invalid_body"},
                            status_code=400)
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    if body.get("from") and body["from"] != caller:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    assignee = body.get("to") or body.get("assignee") or ""
    text = body.get("text") or body.get("title") or ""
    parent_id = body.get("parent_id") or None
    if assignee not in MEMBERS:
        return JSONResponse({"ok": False, "error": "bad_to"},
                            status_code=400)
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"ok": False, "error": "empty_text"},
                            status_code=400)
    text = text[:MAX_TEXT_LEN]
    now = datetime.now(timezone.utc)
    with _lock:
        parent = _tasks.get(parent_id) if parent_id else None
        if parent_id and parent is None:
            return JSONResponse({"ok": False, "error": "bad_parent"},
                                status_code=400)
        if parent is not None and not _task_visible(parent, caller):
            return JSONResponse({"ok": False, "error": "forbidden"},
                                status_code=403)
        if parent is not None and parent["status"] in TASK_TERMINAL:
            return JSONResponse({"ok": False, "error": "parent_terminal",
                                 "parent_status": parent["status"]},
                                status_code=409)
        depth = parent["depth"] + 1 if parent else 1
        chain_id = parent["chain_id"] if parent else None
        forward_count = (sum(1 for t in _tasks.values()
                             if t["chain_id"] == chain_id)
                         if parent else 0)
        if depth > TASK_DEPTH_HARD or forward_count > TASK_FORWARD_HARD:
            return JSONResponse(
                {"ok": False, "error": "chain_limit_exceeded",
                 "depth": depth, "depth_hard": TASK_DEPTH_HARD,
                 "forward_count": forward_count,
                 "forward_hard": TASK_FORWARD_HARD},
                status_code=429)
        warning = (depth > TASK_DEPTH_SOFT
                   or forward_count > TASK_FORWARD_SOFT)
        tid = "t" + _next_id_locked()[1:]
        if chain_id is None:
            chain_id = tid
        task = {"id": tid, "creator": caller, "assignee": assignee,
                "text": text, "status": "working",
                "parent_id": parent_id, "chain_id": chain_id,
                "depth": depth, "created_at": now.timestamp(),
                "updated_at": now.timestamp(), "note": ""}
        _tasks[tid] = task
        _db_write(
            "INSERT INTO tasks (id, creator, assignee, text, status,"
            " parent_id, chain_id, depth, created_at, updated_at, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (tid, caller, assignee, text, "working", parent_id,
             chain_id, depth, now.timestamp(), now.timestamp(), ""))
        _record_task_event_locked(task, caller, None, "working", "")
        receipt = _task_receipt_locked(
            task, caller,
            f"[task:{tid}] new task from {caller} (working): {text}")
        out = _task_public(task, with_events=True)
    log.info("task create id=%s from=%s to=%s depth=%d warn=%s",
             tid, caller, assignee, depth, warning)
    return JSONResponse(
        {"ok": True, "task": out, "receipt_message_id": receipt,
         "chain_warning": warning,
         "forward_count": forward_count}, status_code=201)


@app.get("/v1/tasks")
def list_tasks(request: Request, status: str = "", assignee: str = "",
               creator: str = "", chain_id: str = "", limit: int = 100):
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    if status and status not in TASK_STATES:
        return JSONResponse({"ok": False, "error": "bad_status"},
                            status_code=400)
    limit = max(1, min(limit, 500))
    with _lock:
        items = [_task_public(t) for t in sorted(
            _tasks.values(), key=lambda x: x["created_at"])
            if _task_visible(t, caller)
            and (not status or t["status"] == status)
            and (not assignee or t["assignee"] == assignee)
            and (not creator or t["creator"] == creator)
            and (not chain_id or t["chain_id"] == chain_id)]
    return {"tasks": items[-limit:], "count": min(len(items), limit),
            "total": len(items)}


@app.post("/v1/tasks/kill-switch")
@app.post("/v1/kill-switch")
def kill_switch(request: Request):
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    if caller not in ADMINS:
        return JSONResponse({"ok": False, "error": "admin_only"},
                            status_code=403)
    cancelled = []
    with _lock:
        for task in sorted(_tasks.values(),
                           key=lambda x: x["created_at"]):
            if task["status"] in TASK_TERMINAL:
                continue
            old = task["status"]
            task["status"] = "cancelled"
            task["updated_at"] = time.time()
            task["note"] = f"kill-switch by {caller}"
            _db_write("UPDATE tasks SET status=?, updated_at=?, note=?"
                      " WHERE id=?",
                      ("cancelled", task["updated_at"], task["note"],
                       task["id"]))
            _record_task_event_locked(task, caller, old, "cancelled",
                                      "kill-switch")
            _task_receipt_locked(
                task, caller,
                f"[task:{task['id']}] {old} -> cancelled"
                f" (kill-switch by {caller})")
            cancelled.append(task["id"])
    log.info("kill-switch by=%s cancelled=%d", caller, len(cancelled))
    return {"ok": True, "cancelled": cancelled, "count": len(cancelled)}


@app.get("/v1/tasks/{task_id}")
def get_task(request: Request, task_id: str):
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    with _lock:
        task = _tasks.get(task_id)
        if task is None:
            return JSONResponse({"ok": False, "error": "not_found"},
                                status_code=404)
        if not _task_visible(task, caller):
            return JSONResponse({"ok": False, "error": "forbidden"},
                                status_code=403)
        return {"ok": True, "task": _task_public(task, with_events=True)}


@app.post("/v1/tasks/{task_id}/status")
async def set_task_status(request: Request, task_id: str):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"},
                            status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "invalid_body"},
                            status_code=400)
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    new_status = body.get("status", "")
    note = str(body.get("note") or body.get("result") or "")[:MAX_TEXT_LEN]
    if new_status not in TASK_STATES:
        return JSONResponse({"ok": False, "error": "bad_status",
                             "states": list(TASK_STATES)},
                            status_code=400)
    with _lock:
        task = _tasks.get(task_id)
        if task is None:
            return JSONResponse({"ok": False, "error": "not_found"},
                                status_code=404)
        if not _task_visible(task, caller):
            return JSONResponse({"ok": False, "error": "forbidden"},
                                status_code=403)
        old = task["status"]
        if new_status == old:
            return {"ok": True, "task": _task_public(task, True),
                    "receipt_message_id": None, "unchanged": True}
        if new_status not in TASK_TRANSITIONS[old]:
            return JSONResponse(
                {"ok": False, "error": "bad_transition",
                 "from_status": old, "to_status": new_status,
                 "allowed": list(TASK_TRANSITIONS[old])},
                status_code=409)
        task["status"] = new_status
        task["updated_at"] = time.time()
        if note:
            task["note"] = note
        _db_write("UPDATE tasks SET status=?, updated_at=?, note=?"
                  " WHERE id=?",
                  (new_status, task["updated_at"], task["note"], task_id))
        _record_task_event_locked(task, caller, old, new_status, note)
        receipt = _task_receipt_locked(
            task, caller,
            f"[task:{task_id}] {old} -> {new_status} by {caller}"
            + (f": {note}" if note else ""))
        out = _task_public(task, with_events=True)
    log.info("task status id=%s %s->%s by=%s",
             task_id, old, new_status, caller)
    return {"ok": True, "task": out, "receipt_message_id": receipt}


@app.post("/v1/upload")
async def upload(request: Request, file: UploadFile = File(None)):
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    if file is None:
        return JSONResponse({"ok": False, "error": "no_file"},
                            status_code=400)
    FILE_DIR.mkdir(parents=True, exist_ok=True)
    ext = _safe_ext(file.filename or "")
    fid = uuid.uuid4().hex
    dest = FILE_DIR / (fid + ext)
    size = 0
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_FILE_SIZE:
                    try:
                        os.unlink(dest)
                    except OSError:
                        pass
                    return JSONResponse(
                        {"ok": False, "error": "file_too_large"},
                        status_code=400)
                out.write(chunk)
    finally:
        await file.close()
    now = datetime.now(timezone.utc)
    ctype = _FILE_TYPES.get(ext)
    if ctype is None:
        ctype = (mimetypes.guess_type("x" + ext)[0]
                 or "application/octet-stream")
    with _lock:
        _files[fid] = {
            "id": fid, "filename": file.filename or fid,
            "size": size, "content_type": ctype,
            "created_at": now.timestamp(), "path": str(dest),
        }
        _db_write(
            "INSERT INTO files (id, filename, size, content_type,"
            " created_at, path) VALUES (?, ?, ?, ?, ?, ?)",
            (fid, file.filename or fid, size, ctype,
             now.timestamp(), str(dest)))
    _purge_files()
    log.info("upload id=%s by=%s size=%d", fid, caller, size)
    return {"ok": True, "id": fid, "filename": file.filename or fid,
            "size": size, "url": f"/v1/file/{fid}"}


@app.get("/v1/file/{file_id}")
def download(request: Request, file_id: str):
    caller = _identify(_bearer_key(request))
    if caller is None:
        return JSONResponse({"ok": False, "error": "unauthorized"},
                            status_code=401)
    _purge_files()
    with _lock:
        info = _files.get(file_id)
    if info is None or not os.path.isfile(info["path"]):
        return JSONResponse({"ok": False, "error": "not_found"},
                            status_code=404)
    return FileResponse(info["path"], media_type=info["content_type"],
                        filename=info["filename"])
