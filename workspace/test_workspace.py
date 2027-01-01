"""Run with: python3 -m unittest (no packages and no external network)."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from urllib.parse import quote

from workspace import Config, Handler, Storage, WorkspaceServer


class MemorySocket:
    """Explicit no-network transport for restricted runners; real HTTP parsing."""
    def __init__(self, payload):
        self.input = io.BytesIO(payload)
        self.output = bytearray()

    def settimeout(self, value):
        pass

    def makefile(self, mode, *args):
        return self.input

    def sendall(self, data):
        self.output.extend(data)


class ResponseSocket:
    def __init__(self, data):
        self.data = data

    def makefile(self, *args):
        return io.BytesIO(self.data)


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test-tmp-", dir=Path(__file__).parent)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.keys = {m: "test-only-placeholder-" + m
                     for m in ("alice", "bob", "codex", "gemini")}
        self.env = {"BRIDGE_MEMBERS": ",".join(self.keys),
                    **{"KEY_" + m.upper(): k for m, k in self.keys.items()},
                    "WS_READONLY_MEMBERS": "gemini", "WS_ADMINS": "codex,gemini",
                    "WS_DATA_DIR": str(self.root / "data"),
                    "WS_PORT": "0", "WS_MAX_FILE_MB": "1"}
        self.memory = os.environ.get("WS_TEST_TRANSPORT") == "memory"
        if self.memory:
            config = Config(self.env)
            self.server = SimpleNamespace(config=config, storage=Storage(config))
            return
        self.server = WorkspaceServer(Config(self.env))
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        if self.memory:
            self.server.storage.close()
            self.tmp.cleanup()
            return
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, endpoint="/v1/file", path="shared/test.txt",
                member="alice", body=None, headers=None):
        hdr = {} if member is None else {"Authorization": "Bearer " + self.keys[member]}
        hdr.update(headers or {})
        target = endpoint if path is None else endpoint + "?path=" + quote(path, safe="")
        if self.memory:
            payload = b"" if body is None else body
            if body is not None and "Content-Length" not in hdr:
                hdr["Content-Length"] = str(len(payload))
            if method in ("PUT", "POST") and body is None and "Content-Length" not in hdr:
                hdr["Content-Length"] = "0"
            packet = (method + " " + target + " HTTP/1.0\r\n" +
                      "".join(k + ": " + v + "\r\n" for k, v in hdr.items()) + "\r\n").encode()
            _, data = self.raw(packet + payload)
            resp = http.client.HTTPResponse(ResponseSocket(data))
            resp.begin()
            return resp.status, resp.read(), dict(resp.getheaders())
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request(method, target, body=body, headers=hdr)
            resp = conn.getresponse()
            return resp.status, resp.read(), dict(resp.getheaders())
        finally:
            conn.close()

    def assert_code(self, expected, *args, **kwargs):
        result = self.request(*args, **kwargs)
        self.assertEqual(result[0], expected, result[:2])
        return result

    def raw(self, request):
        if self.memory:
            connection = MemorySocket(request)
            Handler(connection, ("127.0.0.1", 0), self.server)
            response = bytes(connection.output)
            return int(response.split(b" ")[1]), response
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.sendall(request)
            sock.shutdown(socket.SHUT_WR)
            response = b""
            while chunk := sock.recv(65536):
                response += chunk
        return int(response.split(b" ")[1]), response

    def test_health_minimal_and_directories_created(self):
        response = self.assert_code(200, "GET", "/health", None, None)
        self.assertEqual(json.loads(response[1]), {"ok": True, "members": 4})
        for member in self.keys:
            self.assertTrue((self.root / "data/members" / member).is_dir())

    def test_auth_required_and_key_only_in_header(self):
        for method, endpoint in [("GET", "/v1/list"), ("GET", "/v1/file"),
                                 ("PUT", "/v1/file"), ("POST", "/v1/mkdir"),
                                 ("DELETE", "/v1/file")]:
            with self.subTest(method=method):
                self.assert_code(401, method, endpoint, "shared", None)
        self.assert_code(401, "GET", member=None, headers={"Authorization": "Bearer wrong"})
        self.assert_code(401, "GET", "/v1/list?path=shared&key=" + self.keys["alice"],
                         None, None)

    def test_own_home_binary_roundtrip_and_overwrite(self):
        data = bytes(range(256)) * 1000
        self.assert_code(200, "PUT", path="members/alice/blob.bin", body=data)
        result = self.assert_code(200, "GET", path="members/alice/blob.bin")
        self.assertEqual(result[1], data)
        self.assertEqual(result[2]["Content-Type"], "application/octet-stream")
        self.assert_code(200, "PUT", path="members/alice/blob.bin", body=b"")
        self.assertEqual(self.request("GET", path="members/alice/blob.bin")[1], b"")

    def test_other_home_forbidden_every_operation(self):
        for method, endpoint in [("GET", "/v1/list"), ("GET", "/v1/file"),
                                 ("PUT", "/v1/file"), ("POST", "/v1/mkdir"),
                                 ("DELETE", "/v1/file")]:
            self.assert_code(403, method, endpoint, "members/bob/file", body=b"")

    def test_shared_list_mkdir_delete_and_unicode(self):
        self.assert_code(200, "POST", "/v1/mkdir", "shared/tasks/task-1")
        self.assert_code(200, "POST", "/v1/mkdir", "shared/tasks/task-1")
        path = "shared/tasks/task-1/成果 + #%.txt"
        self.assert_code(200, "PUT", path=path, body=b"ready")
        self.assertEqual(self.assert_code(200, "GET", path=path, member="bob")[1], b"ready")
        listing = json.loads(self.assert_code(200, "GET", "/v1/list",
                                             "shared/tasks/task-1/")[1])
        self.assertEqual(listing["entries"], [{"name": "成果 + #%.txt", "path": path,
                                              "size": 5, "type": "file"}])
        self.assert_code(200, "DELETE", path=path, member="bob")
        self.assert_code(404, "GET", path=path)
        self.assert_code(409, "DELETE", path="shared/tasks")

    def test_readonly_overrides_admin_and_own_home(self):
        self.assert_code(200, "PUT", body=b"hello")
        self.assert_code(200, "GET", member="gemini")
        self.assert_code(200, "GET", "/v1/list", "shared", "gemini")
        for method, endpoint in [("PUT", "/v1/file"), ("POST", "/v1/mkdir"),
                                 ("DELETE", "/v1/file")]:
            self.assert_code(403, method, endpoint, "shared/test.txt", "gemini", b"")
            self.assert_code(403, method, endpoint, "members/gemini/file", "gemini", b"")
        for path in ("members/alice", "members/gemini"):
            self.assert_code(403, "GET", "/v1/list", path, "gemini")

    def test_admin_reads_all_but_cannot_write_other_home(self):
        self.assert_code(200, "PUT", path="members/alice/note", body=b"private")
        self.assert_code(200, "GET", path="members/alice/note", member="codex")
        self.assert_code(200, "GET", "/v1/list", "members/alice", "codex")
        for method, endpoint in [("PUT", "/v1/file"), ("POST", "/v1/mkdir"),
                                 ("DELETE", "/v1/file")]:
            self.assert_code(403, method, endpoint, "members/alice/note", "codex", b"")
        self.assert_code(200, "PUT", path="members/codex/note", member="codex", body=b"ok")
        self.assert_code(200, "PUT", member="codex", body=b"ok")

    def test_traversal_absolute_and_namespace_roots(self):
        for path in ("../outside", "shared/../members/bob/file", "/etc/passwd",
                     "shared//file", "shared/./file", "shared/../../x",
                     "shared\\..\\x", "C:\\data", "shared/a\x00b", "", "members",
                     "unknown/file", "members/unknown/file", "shared/%2e%2e/.."):
            with self.subTest(path=path):
                self.assert_code(403, "GET", path=path)
                self.assert_code(403, "PUT", path=path, body=b"x")
        self.assert_code(403, "GET", "/v1/list", "members", "codex")
        for path in ("shared", "members/alice"):
            self.assert_code(403, "PUT", path=path, body=b"")
            self.assert_code(403, "DELETE", path=path)

    def test_secret_names_forbidden_case_insensitive_all_components(self):
        for name in (".env", ".ENV.local", "token.key", "TOKEN.KEY", "mySecret.txt",
                     "id_rsa", "id_rsa.pub", "id_ed25519", "auth.pem", "credentials.json",
                     ".ws-upload-test", "secret-dir/file"):
            with self.subTest(name=name):
                self.assert_code(403, "PUT", path="shared/" + name, body=b"x")
                self.assert_code(403, "GET", path="shared/" + name)
                self.assert_code(403, "POST", "/v1/mkdir", "shared/" + name)
        (self.root / "data/shared/.env").write_text("test-only")
        self.assertEqual(json.loads(self.request("GET", "/v1/list", "shared")[1])["entries"], [])

    def test_symlink_file_parent_and_namespace_escape(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file").write_bytes(b"outside")
        shared = self.root / "data/shared"
        (shared / "link").symlink_to(outside / "file")
        (shared / "dir").symlink_to(outside, target_is_directory=True)
        for path in ("shared/link", "shared/dir/file"):
            for method in ("GET", "PUT", "DELETE"):
                self.assert_code(403, method, path=path, body=b"" if method == "PUT" else None)
        self.assert_code(403, "POST", "/v1/mkdir", "shared/dir/new")
        self.assert_code(403, "GET", "/v1/list", "shared/dir")
        self.assertEqual(json.loads(self.request("GET", "/v1/list", "shared")[1])["entries"], [])
        self.assertEqual((outside / "file").read_bytes(), b"outside")
        self.assertFalse((outside / "new").exists())
        (self.root / "data/members/alice").rmdir()
        (self.root / "data/members/alice").symlink_to(self.root / "data/members/bob")
        self.assert_code(403, "PUT", path="members/alice/leak", body=b"x")

    def test_hardlinks_and_special_files_rejected_without_blocking(self):
        outside = self.root / "outside-file"
        outside.write_text("test-only")
        os.link(outside, self.root / "data/shared/hardlink")
        os.mkfifo(self.root / "data/shared/fifo")
        for name in ("hardlink", "fifo"):
            self.assert_code(403, "GET", path="shared/" + name)
            self.assert_code(403, "PUT", path="shared/" + name, body=b"x")
            self.assert_code(403, "DELETE", path="shared/" + name)

    def test_upload_limit_and_incomplete_upload_preserve_old_data(self):
        self.assert_code(200, "PUT", body=b"old")
        self.assert_code(413, "PUT", body=b"", headers={"Content-Length": str(1024 * 1024 + 1)})
        code, _ = self.raw(("PUT /v1/file?path=shared/test.txt HTTP/1.0\r\n"
                            "Authorization: Bearer " + self.keys["alice"] +
                            "\r\nContent-Length: 20\r\n\r\nshort").encode())
        self.assertEqual(code, 400)
        self.assertEqual(self.request("GET")[1], b"old")
        self.assertEqual([p.name for p in (self.root / "data/shared").iterdir()], ["test.txt"])
        self.assert_code(200, "PUT", body=b"x" * 1024 * 1024)

    def test_framing_errors(self):
        auth = "Authorization: Bearer " + self.keys["alice"] + "\r\n"
        for fields, expected in [("", 411), ("Content-Length: -1\r\n", 400),
                                 ("Content-Length: 0\r\nContent-Length: 0\r\n", 400),
                                 ("Transfer-Encoding: chunked\r\n", 400)]:
            code, _ = self.raw(("PUT /v1/file?path=shared/a HTTP/1.0\r\n" +
                                auth + fields + "\r\n").encode())
            self.assertEqual(code, expected)

    def test_query_validation_and_no_request_logging(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assert_code(400, "GET", "/v1/list?path=shared&path=members/bob", None)
            self.assert_code(401, "GET", "/v1/list?key=do-not-log-this", None, None)
        self.assertEqual(stderr.getvalue(), "")

    def test_invalid_configuration_fails_closed(self):
        for change in ({"KEY_ALICE": ""}, {"KEY_ALICE": self.keys["bob"]},
                       {"BRIDGE_MEMBERS": "../alice,bob"}, {"WS_ADMINS": "unknown"},
                       {"WS_MAX_FILE_MB": "0"}, {"KEY_ALICE": "CHANGE_ME_alice"},
                       {"BRIDGE_MEMBERS": "alice,alice"},
                       {"BRIDGE_MEMBERS": "secret", "KEY_SECRET": "test-only"},
                       {"BRIDGE_MEMBERS": "a-b,a_b", "KEY_A_B": "placeholder"}):
            with self.subTest(change=list(change)):
                with self.assertRaises(ValueError):
                    Config({**self.env, **change})

    def test_configured_data_root_does_not_follow_symlinks(self):
        outside = self.root / "other-data"
        outside.mkdir()
        link = self.root / "data-link"
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            Storage(Config({**self.env, "WS_DATA_DIR": str(link / "new-directory")}))
        self.assertEqual(list(outside.iterdir()), [])

    def test_concurrent_uploads_and_reads_never_expose_partial_files(self):
        contents = [bytes([n]) * (128 * 1024) for n in range(3)]
        self.assert_code(200, "PUT", body=contents[0])
        barrier = threading.Barrier(4)
        def writer(number):
            barrier.wait(timeout=5)
            for _ in range(12):
                self.assert_code(200, "PUT", body=contents[number])
        def reader():
            barrier.wait(timeout=5)
            for _ in range(24):
                body = self.assert_code(200, "GET")[1]
                self.assertIn(body, contents)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(writer, n) for n in (1, 2)] + [pool.submit(reader) for _ in range(2)]
            for future in futures:
                future.result(timeout=20)
        self.assertEqual([p.name for p in (self.root / "data/shared").iterdir()], ["test.txt"])

    def test_timed_out_upload_cleans_temporary_and_preserves_old_file(self):
        self.assert_code(200, "PUT", body=b"old")
        class TimeoutBody(io.BytesIO):
            reads = 0
            def read(self, size=-1):
                self.reads += 1
                if self.reads > 1:
                    raise TimeoutError("test-only")
                return super().read(size)
        packet = ("PUT /v1/file?path=shared/test.txt HTTP/1.0\r\nAuthorization: Bearer "
                  + self.keys["alice"] + "\r\nContent-Length: 20\r\n\r\nshort").encode()
        connection = MemorySocket(packet)
        connection.input = TimeoutBody(packet)
        Handler(connection, ("127.0.0.1", 0), self.server)
        self.assertIn(b" 408 ", bytes(connection.output).split(b"\r\n")[0])
        self.assertEqual(self.request("GET")[1], b"old")
        self.assertEqual([p.name for p in (self.root / "data/shared").iterdir()], ["test.txt"])

    def test_listing_byte_budget_bounds_long_unicode_paths(self):
        directory = self.root / "data/shared"
        for number in range(8):
            (directory / ("成果" * 30 + str(number))).write_bytes(b"data")
        with patch("workspace.MAX_LIST_BYTES", 2048):
            self.assert_code(413, "GET", "/v1/list", "shared")
        self.assert_code(200, "GET", path="shared/" + "成果" * 30 + "0")

    def test_member_names_cannot_inject_paths_or_environment_names(self):
        for name in ("Alice", "/alice", "a/../../bob", "a\\bob", "a:b", "a\x00b",
                     "a\nb", "a.b", "a" * 65, "用户", "a-secret"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    Config({**self.env, "BRIDGE_MEMBERS": name})

    def test_duplicate_auth_and_malformed_requests_do_not_echo_keys(self):
        token = self.keys["alice"]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code, response = self.raw(("GET /v1/file?path=shared/test.txt HTTP/1.0\r\n"
                                       + ("Authorization: Bearer " + token + "\r\n") * 2
                                       + "\r\n").encode())
        self.assertEqual(code, 401)
        self.assertNotIn(token.encode(), response)
        self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
