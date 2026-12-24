"""Command line: run each process, answer approvals, check status, replay a scenario."""

import argparse
import logging
import os
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from . import approvals, investigator, outbox, replay, sandbox, telemetry, timers, worker
from .clock import RealClock
from .config import Settings
from .db import connect, migrate
from .github import FakeGitHub, RealGitHub
from .triage import ClaudeModel

IDLE_SECONDS = 1.0


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="caretaker")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("api", help="receive webhooks and approvals")
    sub.add_parser("worker", help="handle events and timers")
    sub.add_parser("investigator", help="reproduce bugs in a sandbox (needs Docker)")
    p = sub.add_parser("sandbox", help="build the sandbox image for a repo you have checked out")
    p.add_argument("repo", help="owner/name on GitHub")
    p.add_argument("checkout", type=Path)
    sub.add_parser("outbox", help="post approved comments")
    sub.add_parser("approvals", help="list drafts waiting for you")
    for name in ("approve", "reject"):
        p = sub.add_parser(name, help=f"{name} a draft")
        p.add_argument("id", type=int)
        if name == "approve":
            p.add_argument("--edit", help="post this text instead of the draft")
    sub.add_parser("status", help="show issues and anything that failed for good")
    p = sub.add_parser("replay", help="play a scripted scenario, no accounts needed")
    p.add_argument("scenario", type=Path)
    p.add_argument("--day-seconds", type=float, default=2, help="how long a simulated day takes")
    args = parser.parse_args()
    settings = Settings.from_env()

    match args.command:
        case "api":
            _api(settings)
        case "worker":
            _worker(settings)
        case "investigator":
            _investigator(settings)
        case "sandbox":
            commit = sandbox.build(args.repo, args.checkout)
            print(f"Built {sandbox.image_name(args.repo)} from commit {commit[:10]}")
        case "outbox":
            _outbox(settings)
        case "approvals":
            with connect(settings.database_url) as conn:
                migrate(conn)
                for a in approvals.pending(conn):
                    print(f"[{a['id']}] {a['repo']}#{a['issue_number']} {a['title']}")
                    print(f"    why: {a['reason']}\n    {a['purpose']}: {a['draft']}\n")
        case "approve" | "reject":
            _decide(settings, args)
        case "status":
            _status(settings)
        case "replay":
            sys.exit(_replay(settings, args.scenario, args.day_seconds))


def _api(settings: Settings) -> None:
    import uvicorn

    from .api import create_app

    if not settings.webhook_secret:
        sys.exit("GITHUB_WEBHOOK_SECRET is not set")
    with connect(settings.database_url) as conn:
        migrate(conn)
    host = os.environ.get("HOST", "127.0.0.1")
    uvicorn.run(create_app(settings), host=host, port=int(os.environ.get("PORT", "8000")))


def _refuse_write_token() -> None:
    if os.environ.get("GITHUB_WRITE_TOKEN"):
        sys.exit("This process reads untrusted text, so it must not be given GITHUB_WRITE_TOKEN")


def _investigator(settings: Settings) -> None:
    _refuse_write_token()
    telemetry.setup("investigator")
    clock, model = RealClock(), investigator.ClaudeInvestigator(settings)
    with connect(settings.database_url) as conn:
        migrate(conn)
        investigator.setup(conn)
        _forever(lambda: investigator.run_once(conn, settings, clock, model, sandbox.DockerSandbox))


def _worker(settings: Settings) -> None:
    _refuse_write_token()
    telemetry.setup("worker")
    clock, model = RealClock(), ClaudeModel(settings)
    with connect(settings.database_url) as conn:
        migrate(conn)
        for repo in settings.allowed_repos:
            timers.schedule_summary(conn, repo, clock.now())
        _forever(lambda: worker.tick(conn, settings, clock, model))


def _outbox(settings: Settings) -> None:
    telemetry.setup("outbox")
    token = os.environ.get("GITHUB_WRITE_TOKEN")
    with connect(settings.database_url) as conn:
        migrate(conn)
        if token:
            github = RealGitHub(token)
        else:
            logging.warning("GITHUB_WRITE_TOKEN is not set: comments are only saved locally")
            github = FakeGitHub(conn)
        _forever(lambda: outbox.send_once(conn, settings, RealClock(), github))


def _forever(step) -> None:
    # A lost database connection ends the process. Docker restarts it, and leases do the rest.
    try:
        while True:
            if not step():
                time.sleep(IDLE_SECONDS)
    except KeyboardInterrupt:
        pass


def _decide(settings: Settings, args: argparse.Namespace) -> None:
    with connect(settings.database_url) as conn:
        migrate(conn)
        try:
            approvals.decide(
                conn,
                args.id,
                approve=args.command == "approve",
                edited=getattr(args, "edit", None),
                now=RealClock().now(),
            )
        except approvals.NotPending:
            sys.exit("That draft is already decided or out of date")
    print("Saved. The worker will pick it up.")


def _status(settings: Settings) -> None:
    with connect(settings.database_url) as conn:
        migrate(conn)
        for w in conn.execute("select * from work_items order by repo, issue_number"):
            print(
                f"{w['repo']}#{w['issue_number']:<5} {w['state']:<20} ${w['spent_usd']:.3f}  "
                f"{w['title']}"
            )
        for table in ("inbox", "outbox"):
            query = sql.SQL("select id, last_error from {} where status = 'dead' order by id")
            for r in conn.execute(query.format(sql.Identifier(table))):
                print(f"FAILED {table} {r['id']}: {r['last_error']}")


def _replay(settings: Settings, path: Path, day_seconds: float) -> int:
    """Runs in a throwaway database, so it can never touch real data."""
    logging.getLogger().setLevel(logging.WARNING)
    telemetry.setup("replay")
    scenario = replay.load(path)
    name = f"replay_{uuid.uuid4().hex[:12]}"

    def show(r: dict) -> None:
        print(f"{r['happened_at']:%a %d %b %H:%M}  {r['subject'].split('/')[-1]:<16}", end=" ")
        print(f"{r['kind']:<23} {r['outcome'] or r['status']:<21} {r['reason'] or ''}", flush=True)

    try:
        admin = connect(settings.database_url)
    except psycopg.OperationalError as e:
        sys.exit(f"Can't reach Postgres. Is it running?\n{e}")
    with admin:
        admin.execute(sql.SQL("create database {}").format(sql.Identifier(name)))
        try:
            url = make_conninfo(settings.database_url, dbname=name)
            with connect(url) as conn:
                migrate(conn)
                result = replay.run(
                    conn, replace(settings, database_url=url), scenario, day_seconds, show
                )
                print("\nPosted to GitHub (simulated):")
                for c in FakeGitHub(conn).comments():
                    text = c["body"].split("<!--")[0].strip().replace("\n", "\n      ")
                    print(f"  #{c['issue']}: {text}")
        finally:
            admin.execute(sql.SQL("drop database {} with (force)").format(sql.Identifier(name)))
    if result.problems:
        print("\nDID NOT MATCH THE SCENARIO\n" + "\n".join(result.problems))
        return 1
    quiet = sum(r["outcome"] == "stayed_quiet" for r in result.rows)
    print(f"\nMatched the scenario: woke {len(result.rows)} times, stayed quiet {quiet} times.")
    return 0


if __name__ == "__main__":
    main()
