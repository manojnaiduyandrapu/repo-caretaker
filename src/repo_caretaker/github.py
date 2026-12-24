"""The GitHub calls the outbox needs, plus a stand-in for replay and tests."""

from datetime import datetime
from typing import Protocol

import httpx

from .db import Conn


class PermanentError(Exception):
    """Trying again won't help, for example because the issue was deleted."""


class GitHub(Protocol):
    def find_comment(self, repo: str, issue: int, marker: str, since: datetime) -> str | None: ...

    def post_comment(self, repo: str, issue: int, body: str) -> str: ...


class RealGitHub:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(
            base_url="https://api.github.com",
            timeout=20,
            transport=transport,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        response = self._http.request(method, url, **kwargs)
        if response.status_code in (404, 410, 422):
            raise PermanentError(f"GitHub returned {response.status_code}")
        response.raise_for_status()
        return response

    def find_comment(self, repo: str, issue: int, marker: str, since: datetime) -> str | None:
        page = 1
        while True:
            comments = self._send(
                "GET",
                f"/repos/{repo}/issues/{issue}/comments",
                params={"per_page": 100, "page": page, "since": f"{since:%Y-%m-%dT%H:%M:%SZ}"},
            ).json()
            for c in comments:
                if marker in (c["body"] or ""):
                    return str(c["id"])
            if len(comments) < 100:
                return None
            page += 1

    def post_comment(self, repo: str, issue: int, body: str) -> str:
        url = f"/repos/{repo}/issues/{issue}/comments"
        return str(self._send("POST", url, json={"body": body}).json()["id"])


class FakeGitHub:
    """Keeps comments in Postgres, so they survive a killed process like real ones would."""

    def __init__(self, conn: Conn):
        self._conn = conn
        conn.execute(
            """create table if not exists fake_github_comments (
                 id bigint generated always as identity primary key,
                 repo text not null, issue integer not null, body text not null)"""
        )

    def find_comment(self, repo: str, issue: int, marker: str, since: datetime) -> str | None:
        for c in self.comments():
            if (c["repo"], c["issue"]) == (repo, issue) and marker in c["body"]:
                return str(c["id"])
        return None

    def post_comment(self, repo: str, issue: int, body: str) -> str:
        row = self._conn.execute(
            "insert into fake_github_comments (repo, issue, body) values (%s, %s, %s) returning id",
            (repo, issue, body),
        ).fetchone()
        return str(row["id"])

    def comments(self) -> list[dict]:
        return self._conn.execute("select * from fake_github_comments order by id").fetchall()
