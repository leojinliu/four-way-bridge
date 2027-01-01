#!/usr/bin/env python3
"""Small Linux/POSIX workspace server. Python standard library only.

Policy: regular members RW shared + own home; read-only members R shared
ONLY (even when also admin); admins R all homes, W shared + own home.
Never expose the storage root or members index. Never follow symlinks.
The volume is exclusively managed by this process; host root is trusted.
"""

import errno
import hmac
import json
import os
import re
import socket
import stat
import sys
import threading
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class Failure(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def key_env_name(member):
    return "KEY_" + re.sub(r"[^A-Z0-9]", "_", member.upper())


def csv(value):
    return [part.strip() for part in value.split(",") if part.strip()]


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.members = csv(env.get("BRIDGE_MEMBERS", "alice,bob"))
        if (not self.members or len(set(self.members)) != len(self.members)
                or any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", m) or forbidden_name(m)
                       for m in self.members)):
            raise ValueError("BRIDGE_MEMBERS must contain unique lowercase safe IDs")
        names = [key_env_name(m) for m in self.members]
        if len(set(names)) != len(names):
            raise ValueError("member IDs collide in KEY_<MEMBER> mapping")
        self.keys = {m: env.get(key_env_name(m), "") for m in self.members}
        if any(not re.fullmatch(r"[\x21-\x7e]{1,4096}", k)
               or k.startswith("CHANGE_ME") for k in self.keys.values()):
            raise ValueError("each member needs a nonempty, non-placeholder ASCII key")
        if len(set(self.keys.values())) != len(self.keys):
            raise ValueError("member keys must be distinct")
        self.readonly = set(csv(env.get("WS_READONLY_MEMBERS", "")))
        self.admins = set(csv(env.get("WS_ADMINS", "")))
        if (self.readonly | self.admins) - set(self.members):
            raise ValueError("roles reference unknown members")
        self.data_dir = env.get("WS_DATA_DIR", "./workspace-data")
        self.host = env.get("WS_HOST", "127.0.0.1")
        try:
            self.port = int(env.get("WS_PORT", "8010"))
            self.max_file = int(env.get("WS_MAX_FILE_MB", "100")) * 1024 * 1024
        except ValueError:
            raise ValueError("WS_PORT and WS_MAX_FILE_MB must be integers") from None
        if not 0 <= self.port <= 65535 or self.max_file <= 0:
            raise ValueError("invalid port or file limit")


def forbidden_name(name):
    name = name.casefold()
    return (name == ".env" or name.startswith(".env.")
            or name.endswith((".key", ".pem", ".p12", ".pfx"))
            or "secret" in name or "credentials" in name
            or name.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
                                ".ws-upload-")))


def parts_for(path):
    if (not path or path.startswith("/") or "\\" in path or ":" in path
            or len(path.encode("utf-8")) > 4096
            or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        raise Failure(403, "forbidden path")
    parts = path.removesuffix("/").split("/")
    if any(p in ("", ".", "..") or len(p.encode("utf-8")) > 255
           or forbidden_name(p) for p in parts):
        raise Failure(403, "forbidden path")
    return parts


def authorize(config, member, parts, write=False):
    # Read-only wins over admin, including access to the caller's own home.
    shared = parts[0] == "shared"
    home = (len(parts) >= 2 and parts[0] == "members"
            and parts[1] in config.members)
    own = home and parts[1] == member
    if member in config.readonly:
        allowed = shared and not write
    elif write:
        allowed = shared or own
    else:
        allowed = shared or own or (home and member in config.admins)
    if not allowed:
        raise Failure(403, "forbidden")


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
MAX_LIST_BYTES = 1024 * 1024


def open_dir(parent, name, create=False):
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    return os.open(name, DIR_FLAGS, dir_fd=parent)


class Storage:
    def __init__(self, config):
        self.config = config
        # Keep open/fstat atomic with API replacement/deletion. Never hold this
        # lock while receiving or sending a body.
        self.namespace_lock = threading.Lock()
        # Walk even the configured root without following a symlink. No resolve()
        # then open() gap, and mkdir is always relative to an already-open dir.
        absolute = os.path.abspath(config.data_dir)
        if absolute == "/":
            raise ValueError("WS_DATA_DIR must be a dedicated directory")
        fd = os.open("/", DIR_FLAGS)
        try:
            for name in absolute.strip("/").split("/"):
                new_fd = open_dir(fd, name, create=True)
                os.close(fd)
                fd = new_fd
            self.root = fd
            with self.directory(["shared"], create=True):
                pass
            for member in config.members:
                with self.directory(["members", member], create=True):
                    pass
        except BaseException:
            os.close(fd)
            raise

    @contextmanager
    def directory(self, parts, create=False):
        fd = os.dup(self.root)
        try:
            for name in parts:
                new_fd = open_dir(fd, name, create=create)
                os.close(fd)
                fd = new_fd
            yield fd
        finally:
            os.close(fd)

    def close(self):
        os.close(self.root)


def check_regular(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Failure(403, "only regular files with one link are allowed")


def check_target(parent, name, allow_missing=False):
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        if allow_missing:
            return
        raise
    if stat.S_ISDIR(info.st_mode):
        raise Failure(409, "expected a file")
    check_regular(info)


class WorkspaceServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16

    def __init__(self, config):
        self.config = config
        self.storage = Storage(config)
        self.slots = threading.BoundedSemaphore(8)
        try:
            super().__init__((config.host, config.port), Handler)
        except BaseException:
            self.storage.close()
            raise

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.settimeout(1)
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\n"
                                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Never emit request targets, headers, filesystem paths or tracebacks.
        print("workspace: request failed", file=sys.stderr)

    def server_close(self):
        super().server_close()
        self.storage.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "Workspace"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    def setup(self):
        self.request.settimeout(30)
        self.started_response = False
        super().setup()

    def log_message(self, *args):
        pass  # Even malformed URLs / query-string keys must never be logged.

    def send_error(self, code, message=None, explain=None):
        self.json_response(code, {"ok": False, "error": "invalid HTTP request"})

    def headers_for(self, status, length, content_type="application/json"):
        self.started_response = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def json_response(self, status, data):
        body = json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode()
        self.headers_for(status, len(body))
        if self.command != "HEAD":
            self.wfile.write(body)

    def identify(self):
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1:
            raise Failure(401, "unauthorized")
        scheme, sep, token = headers[0].partition(" ")
        if not sep or scheme.lower() != "bearer" or not token.isascii():
            raise Failure(401, "unauthorized")
        member = None
        for candidate, key in self.server.config.keys.items():
            if hmac.compare_digest(token, key):
                member = candidate
        if member is None:
            raise Failure(401, "unauthorized")
        return member

    def body_length(self, required=False):
        if self.headers.get_all("Transfer-Encoding"):
            raise Failure(400, "Transfer-Encoding is not supported")
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            if required:
                raise Failure(411, "Content-Length required")
            return 0
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,18}", lengths[0]):
            raise Failure(400, "invalid Content-Length")
        return int(lengths[0])

    def dispatch(self):
        try:
            self.route()
        except Failure as exc:
            if not self.started_response:
                self.json_response(exc.status, {"ok": False, "error": exc.message})
        except (TimeoutError, socket.timeout):
            if not self.started_response:
                self.json_response(408, {"ok": False, "error": "request timeout"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError as exc:
            code = {errno.ENOENT: 404, errno.ELOOP: 403, errno.ENOTDIR: 403,
                    errno.EACCES: 403, errno.EPERM: 403, errno.EISDIR: 409,
                    errno.EEXIST: 409, errno.ENOSPC: 507, errno.EDQUOT: 507,
                    errno.ENAMETOOLONG: 403}.get(exc.errno, 500)
            if not self.started_response:
                self.json_response(code, {"ok": False, "error": "filesystem request failed"})
        except (ValueError, UnicodeError):
            if not self.started_response:
                self.json_response(400, {"ok": False, "error": "invalid request"})

    do_GET = do_PUT = do_POST = do_DELETE = dispatch

    def route(self):
        target = urlsplit(self.path)
        if target.scheme or target.netloc or target.fragment:
            raise Failure(403, "origin-form request required")
        if self.command == "GET" and target.path == "/health":
            if target.query or self.body_length():
                raise Failure(400, "health takes no parameters or body")
            self.json_response(200, {"ok": True, "members": len(self.server.config.members)})
            return
        member = self.identify()
        allowed = {("GET", "/v1/list"), ("GET", "/v1/file"),
                   ("PUT", "/v1/file"), ("POST", "/v1/mkdir"),
                   ("DELETE", "/v1/file")}
        if (self.command, target.path) not in allowed:
            raise Failure(404, "unknown endpoint")
        query = parse_qs(target.query, keep_blank_values=True, errors="strict",
                         max_num_fields=4)
        if set(query) != {"path"} or len(query["path"]) != 1:
            raise Failure(400, "exactly one path parameter is required")
        parts = parts_for(query["path"][0])
        write = self.command != "GET"
        authorize(self.server.config, member, parts, write)
        length = self.body_length(required=self.command == "PUT")
        if self.command != "PUT" and length:
            raise Failure(400, "body is not supported here")
        if target.path == "/v1/list":
            self.list_directory(parts)
        elif target.path == "/v1/mkdir":
            with self.server.storage.directory(parts, create=True):
                pass
            self.json_response(200, {"ok": True, "path": "/".join(parts)})
        elif self.command == "GET":
            self.download(parts)
        else:
            # Namespace roots may never be replaced or removed.
            if len(parts) < (2 if parts[0] == "shared" else 3):
                raise Failure(403, "namespace root is protected")
            if self.command == "PUT":
                if length > self.server.config.max_file:
                    raise Failure(413, "file exceeds WS_MAX_FILE_MB")
                self.upload(parts, length)
            else:
                with self.server.storage.directory(parts[:-1]) as parent:
                    with self.server.storage.namespace_lock:
                        check_target(parent, parts[-1])
                        os.unlink(parts[-1], dir_fd=parent)
                        os.fsync(parent)
                self.json_response(200, {"ok": True})

    def list_directory(self, parts):
        entries = []
        # Bound serialized size as well as entry count: long repeated parent
        # paths and escaped Unicode otherwise multiply memory use per client.
        byte_count = len(json.dumps({"ok": True, "path": "/".join(parts),
                                     "entries": []}, ensure_ascii=True).encode())
        with self.server.storage.directory(parts) as fd:
            with os.scandir(fd) as iterator:
                count = 0
                for entry in iterator:
                    count += 1
                    if count > 10000:
                        raise Failure(413, "directory has too many entries")
                    try:
                        parts_for(entry.name)
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            kind, size = "directory", None
                        else:
                            check_regular(info)
                            kind, size = "file", info.st_size
                    except (Failure, FileNotFoundError, UnicodeError):
                        continue
                    item = {"name": entry.name, "path": "/".join(parts + [entry.name]),
                            "type": kind, "size": size}
                    byte_count += len(json.dumps(item, ensure_ascii=True).encode()) + 1
                    if byte_count > MAX_LIST_BYTES:
                        raise Failure(413, "directory listing exceeds byte limit")
                    entries.append(item)
        entries.sort(key=lambda item: item["name"])
        self.json_response(200, {"ok": True, "path": "/".join(parts), "entries": entries})

    def download(self, parts):
        with self.server.storage.directory(parts[:-1]) as parent:
            with self.server.storage.namespace_lock:
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                             | os.O_CLOEXEC, dir_fd=parent)
                try:
                    info = os.fstat(fd)
                    check_regular(info)
                except BaseException:
                    os.close(fd)
                    raise
            with os.fdopen(fd, "rb") as source:
                self.headers_for(200, info.st_size, "application/octet-stream")
                remaining = info.st_size
                while remaining:
                    block = source.read(min(65536, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)

    def upload(self, parts, length):
        with self.server.storage.directory(parts[:-1]) as parent:
            check_target(parent, parts[-1], allow_missing=True)
            temporary = ".ws-upload-" + uuid.uuid4().hex
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as out:
                    remaining = length
                    while remaining:
                        block = self.rfile.read(min(65536, remaining))
                        if not block:
                            raise Failure(400, "incomplete upload")
                        out.write(block)
                        remaining -= len(block)
                    out.flush()
                    os.fsync(out.fileno())
                with self.server.storage.namespace_lock:
                    check_target(parent, parts[-1], allow_missing=True)
                    os.replace(temporary, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
                    os.fsync(parent)
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass
        self.json_response(200, {"ok": True, "path": "/".join(parts), "size": length})


def main():
    os.umask(0o077)
    try:
        server = WorkspaceServer(Config())
    except (ValueError, OSError):
        # Config values / paths can contain credentials, so do not echo them.
        print("workspace: invalid configuration or inaccessible data directory", file=sys.stderr)
        return 1
    print("workspace: ready", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
