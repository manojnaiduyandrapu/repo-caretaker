"""Runs a test written by the model inside a throwaway container.

The code is untrusted: a stranger's issue text may have steered the model that wrote it. So the
container has no network, no secrets, no write access outside a small /tmp, and hard limits.
"""

import subprocess
import tarfile
import tempfile
import threading
import uuid
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Literal, Protocol

TEST_SECONDS = 30
MAX_OUTPUT = 6_000
MAX_FILE = 40_000
LOCKED_DOWN = [
    *("--network", "none"),
    "--read-only",
    *("--tmpfs", "/tmp:size=64m"),
    *("--user", "65534:65534"),
    *("--cap-drop", "ALL"),
    *("--security-opt", "no-new-privileges"),
    *("--memory", "512m", "--memory-swap", "512m"),
    *("--cpus", "1"),
    *("--pids-limit", "128"),
    *("--log-driver", "none"),
    *("--env", "HOME=/tmp"),
    *("--env", "PYTHONDONTWRITEBYTECODE=1"),
]
# Unexpected exit codes become 2, so they can't be mistaken for Docker's own 125 to 127.
RUN_TEST = f"""
cat > /tmp/test_report.py
timeout -k 2 {TEST_SECONDS} python -m pytest -q --tb=short -p no:cacheprovider \
    --rootdir /tmp /tmp/test_report.py > /tmp/out 2>&1
code=$?
tail -c {MAX_OUTPUT} /tmp/out
case $code in 0|1|124|137) exit $code;; *) exit 2;; esac
"""


class SandboxError(Exception):
    """Docker itself failed, which says nothing about the bug."""


class NoSandbox(Exception):
    """No image has been built for this repo."""


@dataclass(frozen=True)
class TestRun:
    __test__ = False  # not a pytest class

    # 'error' means the test could not run properly, for example because of a syntax error.
    result: Literal["passed", "failed", "error", "timeout"]
    output: str


class Sandbox(Protocol):
    commit: str

    def list_files(self) -> list[str]: ...

    def read_file(self, path: str) -> str | None: ...

    def run_test(self, code: str) -> TestRun: ...


def image_name(repo: str) -> str:
    return f"caretaker-sandbox/{repo.lower()}"


class DockerSandbox:
    def __init__(self, repo: str):
        found = subprocess.run(
            [
                *("docker", "image", "inspect", image_name(repo)),
                *("--format", '{{.Id}} {{index .Config.Labels "caretaker.commit"}}'),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if found.returncode:
            if "no such image" in found.stderr.lower():
                raise NoSandbox(repo)
            raise SandboxError(found.stderr.strip()[:300])
        # Pinned by ID, so a rebuild can't change the code halfway through.
        self._image, self.commit = found.stdout.split()

    def list_files(self) -> list[str]:
        _, out = self._run("find . -type f | sort | head -n 300", limit=MAX_FILE)
        return [line.removeprefix("./") for line in out.splitlines()]

    def read_file(self, path: str) -> str | None:
        code, out = self._run(f'head -c {MAX_FILE} -- "$1"', path, limit=MAX_FILE)
        return out if code == 0 else None

    def run_test(self, code: str) -> TestRun:
        exit_code, out = self._run(RUN_TEST, stdin=code, limit=MAX_OUTPUT)
        results = {0: "passed", 1: "failed", 124: "timeout", 137: "timeout"}
        return TestRun(results.get(exit_code, "error"), out)

    def _run(self, script: str, *args: str, stdin: str = "", limit: int) -> tuple[int, str]:
        name = f"caretaker-{uuid.uuid4().hex}"
        command = ["docker", "run", "--rm", "--init", "-i", "--pull", "never", "--name", name]
        command += [*LOCKED_DOWN, self._image, "sh", "-c", script, "sh", *args]
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )

        def kill() -> None:
            subprocess.Popen(
                ["docker", "kill", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ).wait()

        # A backstop: the script has its own shorter limit.
        timer = threading.Timer(TEST_SECONDS + 20, kill)
        timer.start()
        try:
            try:
                process.stdin.write(stdin.encode())
                process.stdin.close()
            except BrokenPipeError:
                pass
            out = process.stdout.read(limit + 1)  # never more, whatever the code prints
            if len(out) > limit:
                threading.Thread(target=kill, daemon=True).start()
                # Docker can't stop a container whose output nobody reads, so read and discard.
                while process.stdout.read(65_536):
                    pass
            process.stdout.close()
            code = process.wait(timeout=TEST_SECONDS + 60)
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
        text = out[:limit].decode(errors="replace").replace("\0", "")
        if code in (125, 126, 127):
            raise SandboxError(text[:300])
        return code, text


def build(repo: str, checkout: Path) -> str:
    """Builds the image from the last commit, so ignored files such as .env never get in."""
    git = ["git", "-C", str(checkout)]
    commit = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    with tempfile.TemporaryDirectory() as folder:
        context = Path(folder)
        archive = context / "repo.tar"
        subprocess.run([*git, "archive", "--output", str(archive), commit], check=True)
        with tarfile.open(archive) as tar:
            tar.extractall(context / "repo", filter="data")
        archive.unlink()
        dockerfile = files("repo_caretaker") / "sandbox_image" / "Dockerfile"
        (context / "Dockerfile").write_text(dockerfile.read_text())
        subprocess.run(
            [
                *("docker", "build", "--quiet", "--tag", image_name(repo)),
                *("--label", f"caretaker.commit={commit}", folder),
            ],
            check=True,
        )
    return commit


class ScriptedSandbox:
    """Canned results for replay, which must run without starting containers."""

    commit = "0" * 40

    def __init__(self, script: dict):
        self._script = script

    def list_files(self) -> list[str]:
        return list(self._script["files"])

    def read_file(self, path: str) -> str | None:
        return self._script["files"].get(path)

    def run_test(self, code: str) -> TestRun:
        return TestRun(**self._script["test_run"])
