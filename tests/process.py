"""One pass of the real worker or outbox in its own process, so tests can kill it."""

import sys
from dataclasses import replace

from conftest import BASE, REPO, STEPS, FakeSandbox, StubModel

from repo_caretaker import investigator, outbox, worker
from repo_caretaker.clock import RealClock
from repo_caretaker.db import connect
from repo_caretaker.github import FakeGitHub

role, url = sys.argv[1:]
settings = replace(
    BASE,
    database_url=url,
    allowed_repos=frozenset({REPO}),
    control_issue=1,
    lease_seconds=0.2,
    investigation_lease_seconds=0.2,
)
with connect(url) as conn:
    if role == "worker":
        model = StubModel()
        worked = worker.run_once(conn, settings, model)
        print(f"worked={worked} model_calls={model.calls}")
    elif role == "investigator":
        scripted = investigator.ScriptedInvestigator({"github:inv": STEPS})
        sandbox = FakeSandbox()
        worked = investigator.run_once(conn, settings, RealClock(), scripted, lambda _: sandbox)
        print(f"worked={worked} model_calls={scripted.calls} test_runs={sandbox.runs}")
    else:
        worked = outbox.send_once(conn, settings, RealClock(), FakeGitHub(conn))
        print(f"worked={worked}")
