"""One pass of the real worker or outbox in its own process, so tests can kill it."""

import sys
from dataclasses import replace

from conftest import BASE, REPO, StubModel

from repo_caretaker import outbox, worker
from repo_caretaker.clock import RealClock
from repo_caretaker.db import connect
from repo_caretaker.github import FakeGitHub

role, url = sys.argv[1:]
settings = replace(
    BASE, database_url=url, allowed_repos=frozenset({REPO}), control_issue=1, lease_seconds=0.2
)
with connect(url) as conn:
    if role == "worker":
        model = StubModel()
        worked = worker.run_once(conn, settings, model)
        print(f"worked={worked} model_calls={model.calls}")
    else:
        worked = outbox.send_once(conn, settings, RealClock(), FakeGitHub(conn))
        print(f"worked={worked}")
