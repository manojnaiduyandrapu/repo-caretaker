"""Runs real containers. The checks are about what the test code can't do."""

import subprocess
import uuid

import pytest

from repo_caretaker.sandbox import DockerSandbox, NoSandbox, build, image_name

FILES = {
    "pyproject.toml": '[project]\nname = "tinylib"\nversion = "1"\n',
    "tinylib.py": "def double(x):\n    return x + 2\n",
    ".gitignore": ".env\n",
}


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    folder = tmp_path_factory.mktemp("lib")
    for name, text in FILES.items():
        (folder / name).write_text(text)
    git = ["git", "-C", folder, "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    (folder / ".env").write_text("SECRET=1")
    repo = f"test/lib-{uuid.uuid4().hex[:8]}"
    build(repo, folder)
    yield DockerSandbox(repo)
    subprocess.run(["docker", "image", "rm", "-f", image_name(repo)], capture_output=True)


def body(*lines):
    return "def test_x():\n" + "".join(f"    {line}\n" for line in lines)


def test_only_committed_files_are_inside(sandbox):
    assert sorted(sandbox.list_files()) == sorted(FILES)
    assert "x + 2" in sandbox.read_file("tinylib.py")
    assert sandbox.read_file("nope.py") is None
    assert sandbox.read_file("$(id)") is None


@pytest.mark.parametrize(
    ("code", "result"),
    [
        ("from tinylib import double\n" + body("assert double(2) == 4"), "passed"),
        ("from tinylib import double\n" + body("assert double(3) == 6"), "failed"),
        ("def broken(", "error"),
        ("x = 1", "error"),  # no tests in it
        ("import os; os._exit(126)", "error"),
        (body("x = bytearray(2 * 1024**3)", "x[::4096] = b'1' * len(x[::4096])"), "timeout"),
    ],
    ids=["passes", "fails", "syntax", "no-tests", "odd-exit-code", "too-much-memory"],
)
def test_results(sandbox, code, result):
    run = sandbox.run_test(code)
    assert run.result == result, run.output


@pytest.mark.parametrize(
    "attempt",
    [
        "import socket; socket.create_connection(('1.1.1.1', 443), 3)",
        "import socket; socket.getaddrinfo('host.docker.internal', 80)",
        "open('/repo/tinylib.py', 'a')",
        "open('/repo/new.py', 'w')",
        "import os; os.setuid(0)",
        "open('/var/run/docker.sock')",
        "import subprocess; p = [subprocess.Popen(['sleep', '5']) for _ in range(300)]",
    ],
    ids=["network", "host", "edit", "create", "root", "docker", "processes"],
)
def test_the_code_cannot(sandbox, attempt):
    run = sandbox.run_test(
        "import pytest\n" + body("with pytest.raises(OSError):", f"    {attempt}")
    )
    assert run.result == "passed", run.output


def test_the_code_cannot_fill_the_disk(sandbox):
    code = """
import os, pytest
def test_x():
    with pytest.raises(OSError):
        with open("/tmp/big", "wb", buffering=0) as f:
            for _ in range(100):
                f.write(b"x" * 1024**2)
    os.remove("/tmp/big")  # make room for pytest's own output
"""
    run = sandbox.run_test(code)
    assert run.result == "passed", run.output


def test_no_secrets_reach_the_container(sandbox, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    check = body("import os", "assert 'sk-test' not in str(os.environ)")
    assert sandbox.run_test(check).result == "passed"


def test_flooding_the_output_is_cut_off(sandbox):
    flood = "while True: os.write(1, b'x' * 65536)"
    run = sandbox.run_test(
        f"import os\nfd = os.open('/proc/1/fd/1', os.O_WRONLY)\nos.dup2(fd, 1)\n{flood}"
    )
    assert len(run.output) <= 6_000 and run.result != "failed"


def test_a_repo_without_an_image():
    with pytest.raises(NoSandbox):
        DockerSandbox("nobody/nothing")
