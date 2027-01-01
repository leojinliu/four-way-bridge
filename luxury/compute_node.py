#!/usr/bin/env python3
"""Download a shared task, run one local Docker container, upload artifacts.

Only Python's standard library + local Docker are required. Credentials stay
on the host, outside input/output mounts. Nothing runs on import or --help.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


def safe_parts(path):
    if (not path or path.startswith("/") or "\\" in path or ":" in path
            or len(path.encode("utf-8")) > 4096
            or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        raise ValueError("unsafe path")
    parts = path.split("/")
    for name in parts:
        lower = name.casefold()
        if (name in ("", ".", "..") or len(name.encode()) > 255
                or lower == ".env" or lower.startswith(".env.")
                or lower.endswith((".key", ".pem", ".p12", ".pfx"))
                or "secret" in lower or "credentials" in lower
                or lower.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".ws-upload-"))):
            raise ValueError("unsafe path or credential filename")
    return parts


def read_key(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="ascii") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                or info.st_uid != os.geteuid()):
            raise ValueError("WS_KEY_FILE must be owned by this user, mode 400 or 600")
        key = source.read(4097).strip()
    if not re.fullmatch(r"[\x21-\x7e]{1,4096}", key) or key.startswith("CHANGE_ME"):
        raise ValueError("invalid key file")
    return key


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class WorkspaceClient:
    def __init__(self, url, key):
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("invalid WS_URL")
        if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("use HTTPS or a local tunnel for WS_URL")
        self.url, self.key = url.rstrip("/"), key
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, method, endpoint, path, body=None, size=None):
        headers = {"Authorization": "Bearer " + self.key}
        if size is not None:
            headers["Content-Length"] = str(size)
            headers["Content-Type"] = "application/octet-stream"
        request = Request(self.url + endpoint + "?path=" + quote(path, safe=""),
                          data=body, headers=headers, method=method)
        return self.opener.open(request, timeout=60)

    def json_request(self, method, endpoint, path, body=None, size=None):
        with self.request(method, endpoint, path, body, size) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("response too large")
        result = json.loads(raw)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ValueError("workspace operation failed")
        return result

    def listing(self, path):
        return self.json_request("GET", "/v1/list", path)["entries"]

    def mkdir(self, path):
        self.json_request("POST", "/v1/mkdir", path, b"", 0)

    def upload(self, path, source, size):
        self.json_request("PUT", "/v1/file", path, source, size)


class Budget:
    def __init__(self, total, file_limit, entries=5000):
        self.total, self.file_limit, self.entries = total, file_limit, entries

    def entry(self):
        self.entries -= 1
        if self.entries < 0:
            raise ValueError("too many task entries")

    def consume(self, size):
        self.total -= size
        if self.total < 0:
            raise ValueError("task exceeds total byte limit")


def pull_tree(client, remote, local, budget, depth=0):
    if depth > 32:
        raise ValueError("task nesting too deep")
    entries = client.listing(remote)
    if not isinstance(entries, list):
        raise ValueError("invalid directory listing")
    seen = set()
    for entry in entries:
        budget.entry()
        name = entry["name"]
        if len(safe_parts(name)) != 1 or name in seen:
            raise ValueError("invalid or duplicate entry")
        seen.add(name)
        if depth == 0 and name == "artifacts":
            continue  # Previous runs are outputs, not inputs for the next run.
        # Never trust the server-supplied entry.path for local or remote paths.
        destination = local / name
        remote_path = remote + "/" + name
        if entry["type"] == "directory":
            destination.mkdir(mode=0o700)
            pull_tree(client, remote_path, destination, budget, depth + 1)
        elif entry["type"] == "file":
            count = 0
            with client.request("GET", "/v1/file", remote_path) as response:
                expected = response.headers.get("Content-Length")
                if expected is None or not expected.isdecimal() or int(expected) > budget.file_limit:
                    raise ValueError("invalid or oversized download")
                with destination.open("xb") as out:
                    while block := response.read(65536):
                        count += len(block)
                        budget.consume(len(block))
                        if count > budget.file_limit:
                            raise ValueError("file exceeds byte limit")
                        out.write(block)
                if count != int(expected):
                    raise ValueError("truncated download")
        else:
            raise ValueError("unsupported entry type")


def output_files(root, budget):
    files, directories = [], []

    def walk(directory, depth=0):
        if depth > 32:
            raise ValueError("artifact nesting too deep")
        for child in sorted(directory.iterdir()):
            budget.entry()
            relative = child.relative_to(root).as_posix()
            safe_parts(relative)
            if relative in ("_SUCCESS", ".compute-status.json"):
                raise ValueError("reserved artifact name")
            info = child.lstat()
            if stat.S_ISDIR(info.st_mode):
                directories.append(relative)
                walk(child, depth + 1)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                if info.st_size > budget.file_limit:
                    raise ValueError("artifact exceeds file limit")
                budget.consume(info.st_size)
                files.append((relative, info.st_size))
            else:
                raise ValueError("artifacts must not contain symlinks, hardlinks or special files")
    walk(root)
    return files, directories


def local_docker_command():
    # Pin the endpoint explicitly; a saved remote context must never receive
    # local bind paths. Rootless Docker may supply its own Unix socket.
    host = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
    parsed = urlsplit(host)
    if (parsed.scheme != "unix" or parsed.netloc or not parsed.path.startswith("/")
            or parsed.query or parsed.fragment or any(ord(c) < 32 for c in host)):
        raise ValueError("Docker must use a local Unix socket")
    if os.environ.get("DOCKER_CONTEXT", "default") not in ("", "default"):
        raise ValueError("unset DOCKER_CONTEXT; use a local DOCKER_HOST Unix socket")
    return ["docker", "--host", host]


def private_directory(path):
    path = Path(path).absolute()
    # A symlinked ancestor can redirect local task staging outside its boundary.
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise ValueError("staging directories must not contain symlinks")
    path = path.resolve()
    try:
        path.mkdir(parents=True, mode=0o700)
    except FileExistsError:
        pass
    else:
        # Clear an inherited setgid bit; existing directories are never chmodded.
        path.chmod(0o700)
    info = path.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("work root must belong to this user with mode 700")
    return path


def lock_work_root(root):
    fd = os.open(root / ".compute.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
                 | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    lock = os.fdopen(fd, "r+")
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError("unsafe compute lock file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock
    except BaseException:
        lock.close()
        raise


def run_container(args, inputs, outputs, name):
    # Read-only input is readable by the unprivileged container UID, including
    # when this helper runs as root. Credentials are never among these files.
    for directory, dirs, files in os.walk(inputs):
        os.chmod(directory, 0o555)
        for file in files:
            os.chmod(Path(directory) / file, 0o444)
    uid, gid = os.getuid() or 65534, os.getgid() or 65534
    if os.getuid() == 0:
        os.chown(outputs, uid, gid)
    docker = local_docker_command()
    command = [*docker, "run", "--name", name, "--network", "none",
               "--pull", "never", "--log-driver", "none",
               "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--pids-limit", "128", "--memory", args.memory,
               "--memory-swap", args.memory, "--cpus", args.cpus,
               "--user", f"{uid}:{gid}", "--tmpfs", "/tmp:rw,noexec,nosuid,size=128m,mode=1777",
               "--mount", f"type=bind,src={inputs},dst=/input,readonly",
               "--mount", f"type=bind,src={outputs},dst=/output",
               "--workdir", "/input", "--env", "INPUT_DIR=/input", "--env", "OUTPUT_DIR=/output",
               "--entrypoint", args.command[0], args.image, *args.command[1:]]
    # Docker CLI does not need any bridge/provider credentials from host env.
    child_env = {k: v for k, v in os.environ.items()
                 if k in ("PATH", "HOME", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "DOCKER_CONFIG")}
    try:
        result = subprocess.run(command, env=child_env, timeout=args.timeout,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return result.returncode, False
    except subprocess.TimeoutExpired:
        return 124, True
    finally:
        # Killing the Docker client alone does NOT stop its container.
        cleanup = subprocess.run([*docker, "rm", "-f", name], env=child_env, timeout=30,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if cleanup.returncode != 0:
            raise RuntimeError("container cleanup failed; do not upload live outputs")


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, help="task directory under shared/, e.g. shared/tasks/task-1")
    parser.add_argument("--image", required=True, help="trusted Docker image; prefer a digest")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--memory", default="1g",
                        help="container RAM limit (default: 1g; Hoody: at most 1g, swap disabled)")
    parser.add_argument("--cpus", default="1.5",
                        help="CPU limit (default: 1.5; reserve capacity for Hoody backup bridge + bot)")
    parser.add_argument("--max-total-mb", type=int, default=512)
    parser.add_argument("--max-file-mb", type=int, default=100)
    parser.add_argument("--work-root", default="./compute-runs",
                        help="private mode-700 staging root; one active run per root")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- executable arg ...; write outputs to /output")
    args = parser.parse_args(argv)
    if args.command[:1] == ["--"]:
        args.command = args.command[1:]
    parts = safe_parts(args.task)
    if parts[0] != "shared" or len(parts) < 2:
        parser.error("--task must be a directory below shared/")
    if not args.command or not args.command[0] or args.image.startswith("-"):
        parser.error("provide an image and a command after --")
    if min(args.timeout, args.max_total_mb, args.max_file_mb) <= 0:
        parser.error("limits must be positive")
    if not re.fullmatch(r"[1-9][0-9]*[bkmg]?", args.memory, re.I):
        parser.error("invalid memory limit")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", args.cpus) or float(args.cpus) <= 0:
        parser.error("invalid CPU limit")
    return args


def main(argv=None):
    os.umask(0o077)
    staging = None
    lock = None
    try:
        args = arguments(argv)
        key_file = Path(os.environ["WS_KEY_FILE"])
        key = read_key(key_file)
        client = WorkspaceClient(os.environ.get("WS_URL", "http://127.0.0.1:8010"),
                                 key)
        if not shutil.which("docker"):
            raise ValueError("Docker is required")
        local_docker_command()
        root = Path(args.work_root).absolute()
        # Commas are separators in Docker --mount syntax, not ordinary path bytes.
        if "," in str(root) or "\n" in str(root):
            raise ValueError("unsupported staging path")
        root = private_directory(root)
        if key_file.resolve().is_relative_to(root):
            raise ValueError("keep WS_KEY_FILE outside the work root")
        lock = lock_work_root(root)
        staging = Path(tempfile.mkdtemp(prefix="run-", dir=root))
        inputs, outputs = staging / "input", staging / "output"
        inputs.mkdir(mode=0o700)
        outputs.mkdir(mode=0o700)
        def budget():
            return Budget(args.max_total_mb * 1024 * 1024, args.max_file_mb * 1024 * 1024)
        pull_tree(client, args.task, inputs, budget())
        run_id = uuid.uuid4().hex
        code, timed_out = run_container(args, inputs, outputs, "bridge-compute-" + run_id)
        files, directories = output_files(outputs, budget())
        remote = args.task + "/artifacts/" + run_id
        client.mkdir(remote)
        for directory in directories:
            client.mkdir(remote + "/" + directory)
        for relative, size in files:
            fd = os.open(outputs / relative, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
                    raise ValueError("artifact changed after validation")
                client.upload(remote + "/" + relative, source, size)
        status = json.dumps({"run_id": run_id, "exit_code": code, "timed_out": timed_out}).encode()
        client.upload(remote + "/.compute-status.json", status, len(status))
        if code == 0:
            client.upload(remote + "/_SUCCESS", b"", 0)
        # User-chosen paths could contain the credential value even though the
        # Authorization header itself is never logged.
        print("Artifacts: " + remote.replace(key, "[redacted]"))
        print("Container exit code: " + str(code))
        if code == 0:
            # Restore write permissions for portable cleanup of read-only inputs.
            for directory, _, _ in os.walk(inputs):
                os.chmod(directory, 0o700)
            shutil.rmtree(staging)
        else:
            print("Local staging retained under --work-root.")
        return 0 if code == 0 else 1
    except KeyboardInterrupt:
        return 130
    except Exception:
        # Do not print exception strings: HTTP errors may include credentials.
        print("compute: operation failed; check configuration, limits and permissions", file=sys.stderr)
        if staging is not None:
            print("Local staging retained under --work-root.", file=sys.stderr)
        return 1
    finally:
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
