"""Offline checks for template retry behavior and safe compute staging."""
import importlib.util
import contextlib
import io
import os
from pathlib import Path
import sqlite3
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agents import daemon
from agents.daemon import Worker, is_wake, read_key


spec = importlib.util.spec_from_file_location(
    "compute_node", Path(__file__).resolve().parent.parent / "luxury/compute_node.py")
compute = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compute)


class FakeBridge:
    member = "codex"

    def __init__(self):
        self.sent, self.acked = [], []
        self.fail_ack = False
        self.fail_send = False

    def send(self, *args):
        self.sent.append(args)
        if self.fail_send:
            raise OSError("test-only lost send response")

    def ack(self, mid):
        if self.fail_ack:
            raise OSError("simulated disconnect")
        self.acked.append(mid)


class TemplateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test-tmp-", dir=Path(__file__).parent)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.message = {"id": "test-message-1", "from": "alice", "to": "group", "text": "@codex test"}

    def worker(self, bridge, answer):
        db = sqlite3.connect(self.root / "state.sqlite3")
        self.addCleanup(db.close)
        return Worker(bridge, db, {"alice", "bob"}, answer, lambda: ["test-only-key"])

    def test_sender_allowlist_and_mention_boundary(self):
        self.assertTrue(is_wake(self.message, "codex", {"alice"}))
        for change in ({"text": "@codex-more"}, {"text": "email@codex"},
                       {"text": "no mention"}, {"from": "gemini"}, {"to": "bob"}):
            self.assertFalse(is_wake({**self.message, **change}, "codex", {"alice"}))

    def test_reply_before_ack_and_retry_without_reexecution(self):
        bridge = FakeBridge()
        calls = []
        worker = self.worker(bridge, lambda prompt: calls.append(prompt) or "result test-only-key")
        bridge.fail_ack = True
        with self.assertRaises(OSError):
            worker.process(self.message)
        self.assertEqual(len(calls), 1)
        self.assertEqual(bridge.acked, [])
        self.assertEqual(bridge.sent[0][2], "result [redacted]")
        bridge.fail_ack = False
        worker.process(self.message)
        worker.process(self.message)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(bridge.sent), 1)

    def test_crash_marker_does_not_rerun(self):
        bridge = FakeBridge()
        worker = self.worker(bridge, lambda prompt: self.fail("must not execute twice"))
        worker.db.execute("INSERT INTO jobs VALUES (?, 'started', NULL, 'alice')", (self.message["id"],))
        worker.db.commit()
        worker.process(self.message)
        self.assertIn("没有自动重跑", bridge.sent[0][2])

    def test_ignored_message_is_acked_without_model(self):
        bridge = FakeBridge()
        worker = self.worker(bridge, lambda prompt: self.fail("must not execute"))
        worker.process({**self.message, "from": "gemini"})
        self.assertEqual(bridge.sent, [])
        self.assertEqual(bridge.acked, [self.message["id"]])

    def test_key_files_require_private_mode_and_no_symlink(self):
        path = self.root / "key"
        path.write_text("test-only-key\n")
        path.chmod(0o600)
        self.assertEqual(read_key(path), "test-only-key")
        self.assertEqual(compute.read_key(path), "test-only-key")
        path.chmod(0o644)
        for reader in (read_key, compute.read_key):
            with self.assertRaises(ValueError):
                reader(path)
        link = self.root / "link"
        link.symlink_to(path)
        for reader in (read_key, compute.read_key):
            with self.assertRaises(OSError):
                reader(link)

    def test_download_distrusts_entry_paths_and_rejects_traversal(self):
        class Client:
            name = "result.txt"
            def listing(self, path):
                return [{"name": self.name, "path": "../../escape", "type": "file"}]
            def request(self, method, endpoint, path):
                if path != "shared/task/result.txt":
                    raise AssertionError("server path was trusted")
                response = io.BytesIO(b"result")
                response.headers = {"Content-Length": "6"}
                return response
        client = Client()
        compute.pull_tree(client, "shared/task", self.root, compute.Budget(100, 100))
        self.assertEqual((self.root / "result.txt").read_bytes(), b"result")
        client.name = "../escape"
        with self.assertRaises(ValueError):
            compute.pull_tree(client, "shared/task", self.root, compute.Budget(100, 100))

    def test_artifact_symlinks_secrets_and_limits_rejected(self):
        path = self.root / "result"
        path.write_bytes(b"hello")
        files, directories = compute.output_files(self.root, compute.Budget(100, 100))
        self.assertEqual(files, [("result", 5)])
        self.assertEqual(directories, [])
        with self.assertRaises(ValueError):
            compute.output_files(self.root, compute.Budget(4, 100))
        link = self.root / "link"
        link.symlink_to(path)
        with self.assertRaises(ValueError):
            compute.output_files(self.root, compute.Budget(100, 100))
        link.unlink()
        (self.root / ".env").write_text("test-only")
        with self.assertRaises(ValueError):
            compute.output_files(self.root, compute.Budget(100, 100))

    def test_compute_container_timeout_always_removes_container(self):
        inputs, outputs = self.root / "input", self.root / "output"
        inputs.mkdir()
        outputs.mkdir()
        args = SimpleNamespace(memory="1g", cpus="1.5", timeout=10,
                               command=["python3", "job.py"], image="example:test")
        calls = []
        def run(command, **kwargs):
            calls.append((command, kwargs))
            if "run" in command:
                raise subprocess.TimeoutExpired(command, 10)
            return SimpleNamespace(returncode=0)
        with patch.object(compute.subprocess, "run", side_effect=run), \
             patch.object(compute.os, "getuid", return_value=1000), \
             patch.object(compute.os, "getgid", return_value=1000):
            self.assertEqual(compute.run_container(args, inputs, outputs, "test-run"), (124, True))
        self.assertIn("none", calls[0][0])
        self.assertIn("--read-only", calls[0][0])
        self.assertEqual(calls[1][0], ["docker", "--host", "unix:///var/run/docker.sock", "rm", "-f", "test-run"])
        inputs.chmod(0o700)

    def test_compute_rejects_remote_cleartext_and_url_credentials(self):
        for url in ("http://example.invalid:8010", "https://key@example.invalid",
                    "https://example.invalid?key=test-only", "file:///tmp/test"):
            with self.assertRaises(ValueError):
                compute.WorkspaceClient(url, "test-only")

    def test_compute_pull_run_push_success_and_failure_markers(self):
        key_file = self.root / "member-key"
        key_file.write_text("test-only-key")
        key_file.chmod(0o600)
        for exit_code in (0, 2):
            with self.subTest(exit_code=exit_code):
                uploaded = {}
                directories = []
                class Client:
                    def listing(self, path):
                        return [{"name": "input.txt", "type": "file"}]
                    def request(self, method, endpoint, path):
                        response = io.BytesIO(b"input")
                        response.headers = {"Content-Length": "5"}
                        return response
                    def mkdir(self, path):
                        directories.append(path)
                    def upload(self, path, source, size):
                        body = source if isinstance(source, bytes) else source.read()
                        self_check.assertEqual(len(body), size)
                        uploaded[path] = body
                self_check = self
                def run(args, inputs, outputs, name):
                    self.assertEqual([p.name for p in inputs.iterdir()], ["input.txt"])
                    self.assertEqual((inputs / "input.txt").read_bytes(), b"input")
                    (outputs / "nested").mkdir()
                    (outputs / "nested/result.txt").write_bytes(b"result")
                    return exit_code, False
                work_root = self.root / ("runs-" + str(exit_code))
                with patch.dict(os.environ, {"WS_KEY_FILE": str(key_file)}), \
                     patch.object(compute, "WorkspaceClient", return_value=Client()), \
                     patch.object(compute.shutil, "which", return_value="docker"), \
                     patch.object(compute, "run_container", side_effect=run), \
                     contextlib.redirect_stdout(io.StringIO()):
                    code = compute.main(["--task", "shared/tasks/demo", "--image", "example:test",
                                         "--work-root", str(work_root), "--", "true"])
                self.assertEqual(code, 0 if exit_code == 0 else 1)
                remote = directories[0]
                self.assertEqual(uploaded[remote + "/nested/result.txt"], b"result")
                self.assertIn(remote + "/.compute-status.json", uploaded)
                self.assertEqual(remote + "/_SUCCESS" in uploaded, exit_code == 0)
                self.assertEqual(bool(list(work_root.glob("run-*"))), exit_code != 0)

    def test_nas_deploy_checks_mode_before_docker_and_verifies_health(self):
        source = Path(__file__).resolve().parent.parent / "luxury/deploy-nas.sh"
        script = self.root / "deploy-nas.sh"
        shutil.copyfile(source, script)
        binary = self.root / "bin"
        binary.mkdir()
        calls = self.root / "calls.txt"
        fixtures = {
            "docker": '#!/bin/sh\nprintf "docker-called\\n" >> "$FAKE_CALLS"\nexit 0\n',
            "curl": '#!/bin/sh\nprintf \'{"ok":true,"members":4}\'\n',
            "sleep": '#!/bin/sh\nexit 0\n',
        }
        for name, body in fixtures.items():
            executable = binary / name
            executable.write_text(body)
            executable.chmod(0o700)
        env = {**os.environ, "PATH": str(binary) + os.pathsep + os.environ.get("PATH", ""),
               "FAKE_CALLS": str(calls)}
        result = subprocess.run(["bash", str(script)], env=env, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(calls.exists())
        config = self.root / ".env"
        config.write_text("KEY_ALICE=test-only-placeholder\n")
        config.chmod(0o644)
        result = subprocess.run(["bash", str(script)], env=env, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(calls.exists())
        config.chmod(0o600)
        result = subprocess.run(["bash", str(script)], env=env, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"health check passed", result.stdout)
        self.assertNotIn(b"test-only-placeholder", result.stdout + result.stderr)

    def test_send_failure_recovers_outbox_without_inbox_or_model(self):
        bridge = FakeBridge()
        calls = []
        worker = self.worker(bridge, lambda prompt: calls.append(prompt) or "result")
        bridge.fail_send = True
        with self.assertRaises(OSError):
            worker.process(self.message)
        self.assertEqual(bridge.acked, [])
        self.assertEqual(worker.db.execute("SELECT phase FROM jobs").fetchone(), ("ready",))
        bridge.fail_send = False
        restarted = self.worker(bridge, lambda prompt: self.fail("must not rerun"))
        self.assertFalse(restarted.retry_pending())
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(bridge.sent), 2)
        self.assertEqual(bridge.sent[0], bridge.sent[1])
        self.assertEqual(bridge.acked, [self.message["id"]])

    def test_sent_reply_is_not_resent_after_restart_and_ack_failure(self):
        bridge = FakeBridge()
        bridge.fail_ack = True
        worker = self.worker(bridge, lambda prompt: "result")
        with self.assertRaises(OSError):
            worker.process(self.message)
        self.assertEqual(worker.db.execute("SELECT phase FROM jobs").fetchone(), ("sent",))
        restarted = self.worker(bridge, lambda prompt: self.fail("must not rerun"))
        self.assertTrue(restarted.retry_pending())
        bridge.fail_ack = False
        self.assertFalse(restarted.retry_pending())
        self.assertEqual(len(bridge.sent), 1)
        self.assertEqual(worker.db.execute("SELECT phase FROM jobs").fetchone(), ("done",))

    def test_legacy_database_migration_and_member_binding(self):
        db = sqlite3.connect(self.root / "state.sqlite3")
        db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, phase TEXT NOT NULL, reply TEXT)")
        db.execute("INSERT INTO jobs VALUES (?, 'ready', 'old result')", (self.message["id"],))
        db.commit()
        db.close()
        bridge = FakeBridge()
        worker = self.worker(bridge, lambda prompt: self.fail("must not rerun"))
        worker.process(self.message)
        self.assertEqual(bridge.sent[0][2], "old result")
        bridge.member = "gemini"
        with self.assertRaises(ValueError):
            self.worker(bridge, lambda prompt: "no")

    def test_key_snapshot_redacts_prompt_reply_and_prefixes(self):
        bridge = FakeBridge()
        calls = []
        worker = self.worker(bridge, lambda prompt: calls.append(prompt) or "test-only-key-long test-only-key")
        worker.keys = lambda: ["test-only-key", "test-only-key-long"]
        worker.process({**self.message, "text": "@codex test-only-key-long test-only-key"})
        self.assertNotIn("test-only", calls[0])
        self.assertEqual(bridge.sent[0][2], "[redacted] [redacted]")
        self.assertEqual(worker.db.execute("SELECT reply FROM jobs").fetchone(), ("[redacted] [redacted]",))

    def test_key_read_failure_does_not_start_or_ack_job(self):
        bridge = FakeBridge()
        worker = self.worker(bridge, lambda prompt: self.fail("must not execute"))
        def fail():
            raise OSError("test-only")
        worker.keys = fail
        with self.assertRaises(OSError):
            worker.process(self.message)
        self.assertEqual(worker.db.execute("SELECT count(*) FROM jobs").fetchone(), (0,))
        self.assertEqual(bridge.acked, [])

    def test_pending_failure_does_not_block_other_pending_replies(self):
        bridge = FakeBridge()
        worker = self.worker(bridge, lambda prompt: "result")
        worker.db.executemany("INSERT INTO jobs VALUES (?, 'ready', 'result', 'alice')",
                              [("bad",), ("good",)])
        worker.db.commit()
        send = bridge.send
        def sometimes_fail(mid, *args):
            if mid == "bad":
                raise OSError("test-only")
            send(mid, *args)
        bridge.send = sometimes_fail
        self.assertTrue(worker.retry_pending())
        self.assertEqual(bridge.acked, ["good"])

    def test_outbox_progresses_past_a_full_failed_batch(self):
        bridge = FakeBridge()
        worker = self.worker(bridge, lambda prompt: self.fail("must not execute"))
        worker.db.executemany("INSERT INTO jobs VALUES (?, 'ready', 'result', 'alice')",
                              [("bad-" + str(n),) for n in range(100)] + [("good",)])
        worker.db.commit()
        send = bridge.send
        def sometimes_fail(mid, *args):
            if mid.startswith("bad-"):
                raise OSError("test-only")
            send(mid, *args)
        bridge.send = sometimes_fail
        self.assertTrue(worker.retry_pending())
        self.assertEqual(bridge.acked, [])
        self.assertFalse(worker.retry_pending())
        self.assertEqual(bridge.acked, ["good"])
        self.assertTrue(worker.retry_pending())  # wrap around to retry old failures

    def test_bridge_stable_send_id_and_remote_http_policy(self):
        with patch.dict(os.environ, {"BRIDGE_ALLOW_PRIVATE_HTTP": ""}):
            for url in ("http://example.invalid", "https://key@example.invalid",
                        "https://example.invalid?key=test-only"):
                with self.assertRaises(ValueError):
                    daemon.Bridge(url, "codex", "unused")
        with patch.dict(os.environ, {"BRIDGE_ALLOW_PRIVATE_HTTP": "1"}):
            bridge = daemon.Bridge("http://bridge:8000", "codex", "unused")
        with patch.object(bridge, "request", return_value={"ok": True}) as request:
            bridge.send("original", "alice", "reply")
            bridge.send("original", "alice", "reply")
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        self.assertLessEqual(len(request.call_args.args[1]["client_msg_id"]), 128)

    def test_private_directories_and_files_reject_links_and_public_modes(self):
        for make in (daemon.private_directory, compute.private_directory):
            private = self.root / (make.__module__ + "-private")
            self.assertEqual(make(private), private)
            (private / "child").mkdir()
            self.assertEqual(make(private / "child/.."), private)
            private.chmod(0o755)
            with self.assertRaises(ValueError):
                make(private)
            private.chmod(0o700)
            link = private.with_name(private.name + "-link")
            link.symlink_to(private, target_is_directory=True)
            with self.assertRaises(ValueError):
                make(link / "child")
            ordinary_file = private / "ordinary"
            ordinary_file.write_text("test-only")
            ordinary_file.chmod(0o700)
            with self.assertRaises(ValueError):
                make(ordinary_file)
        original = self.root / "original"
        original.write_text("test-only")
        original.chmod(0o600)
        link = self.root / "jobs.sqlite3"
        link.symlink_to(original)
        with self.assertRaises(OSError):
            daemon.private_file(link)
        link.unlink()
        os.link(original, link)
        with self.assertRaises(ValueError):
            daemon.private_file(link)

    def test_compute_hoody_limits_and_disabled_docker_logs_swap_pull(self):
        args = compute.arguments(["--task", "shared/tasks/demo", "--image", "example:test", "--", "true"])
        self.assertEqual((args.memory, args.cpus), ("1g", "1.5"))
        inputs, outputs = self.root / "input", self.root / "output"
        inputs.mkdir()
        outputs.mkdir()
        with patch.object(compute.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run, \
             patch.object(compute.os, "getuid", return_value=1000), \
             patch.object(compute.os, "getgid", return_value=1000), \
             patch.dict(os.environ, {"OPENAI_API_KEY": "test-only", "SOME_OTHER_TOKEN": "test-only"}):
            self.assertEqual(compute.run_container(args, inputs, outputs, "test-run"), (0, False))
        command = run.call_args_list[0].args[0]
        for flag, value in (("--memory", "1g"), ("--memory-swap", "1g"), ("--cpus", "1.5"),
                            ("--log-driver", "none"), ("--pull", "never")):
            self.assertEqual(command[command.index(flag) + 1], value)
        self.assertNotIn("SOME_OTHER_TOKEN", run.call_args_list[0].kwargs["env"])
        inputs.chmod(0o700)

    def test_compute_rejects_remote_docker_and_locks_work_root(self):
        for host in ("ssh://example.invalid", "tcp://example.invalid:2375", "unix://example.invalid/socket"):
            with patch.dict(os.environ, {"DOCKER_HOST": host}):
                with self.assertRaises(ValueError):
                    compute.local_docker_command()
        with patch.dict(os.environ, {"DOCKER_CONTEXT": "remote"}):
            with self.assertRaises(ValueError):
                compute.local_docker_command()
        with compute.lock_work_root(self.root):
            with self.assertRaises(BlockingIOError):
                compute.lock_work_root(self.root)
        with compute.lock_work_root(self.root):
            pass

    def test_compute_cleanup_failure_prevents_output_collection(self):
        inputs, outputs = self.root / "input", self.root / "output"
        inputs.mkdir()
        outputs.mkdir()
        args = SimpleNamespace(memory="1g", cpus="1.5", timeout=10, command=["true"], image="example:test")
        with patch.object(compute.subprocess, "run", side_effect=[SimpleNamespace(returncode=0),
                                                                  SimpleNamespace(returncode=1)]), \
             patch.object(compute.os, "getuid", return_value=1000), \
             patch.object(compute.os, "getgid", return_value=1000):
            with self.assertRaises(RuntimeError):
                compute.run_container(args, inputs, outputs, "test-run")
        inputs.chmod(0o700)

    def test_download_truncation_and_total_size_fail_closed(self):
        class Client:
            declared = "10"
            def listing(self, path):
                return [{"name": "input.txt", "type": "file"}]
            def request(self, *args):
                response = io.BytesIO(b"short")
                response.headers = {"Content-Length": self.declared}
                return response
        client = Client()
        for number, (total, file_limit, declared) in enumerate(((100, 100, "10"), (4, 100, "5"),
                                                               (100, 4, "5"))):
            local = self.root / str(number)
            local.mkdir()
            client.declared = declared
            with self.assertRaises(ValueError):
                compute.pull_tree(client, "shared/task", local, compute.Budget(total, file_limit))

    def test_nas_config_error_does_not_echo_credentials(self):
        script = self.root / "deploy-nas.sh"
        shutil.copyfile(Path(__file__).resolve().parent.parent / "luxury/deploy-nas.sh", script)
        config = self.root / ".env"
        config.write_text("KEY_ALICE=test-only-value\n")
        config.chmod(0o600)
        binary = self.root / "bin"
        binary.mkdir()
        docker = binary / "docker"
        docker.write_text('#!/bin/sh\ncase "$*" in *version*) exit 0;; esac\necho test-only-value >&2\nexit 1\n')
        docker.chmod(0o700)
        result = subprocess.run(["bash", str(script)], capture_output=True, timeout=5,
                                env={**os.environ, "PATH": str(binary) + os.pathsep + os.environ.get("PATH", "")})
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(b"test-only-value", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
