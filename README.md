# repo-caretaker

An always-on agent that looks after a GitHub repo. It sleeps until something happens, does one short piece of work, and asks before it says anything in public.

> **Status: work in progress.** The always-on core works and is tested. The background investigation (reproducing bugs in a sandbox) is not built yet. First quality results are in [caretaker-evals](https://github.com/manojnaiduyandrapu/caretaker-evals).

## Try it

You need Docker. No accounts or API keys.

```bash
docker compose run --rm --build demo
```

This plays two and a half weeks in a small repo in under a minute, through the same code that handles real webhooks. The model's answers are scripted, so the demo shows how the system behaves, not how good the model is.

```
Mon 05 Jan 10:00  tinycache#12   issue_opened      asked_approval        The report has no version or steps to reproduce.
Wed 07 Jan 14:00  tinycache      ci_finished       stayed_quiet          One failure may be a flake.
Wed 07 Jan 16:00  tinycache      ci_finished       told_maintainer       Two failures in a row is not a flake.
Mon 12 Jan 10:30  tinycache#12   follow_up         asked_approval        The reporter hasn't replied.
Fri 16 Jan 15:00  tinycache      weekly_summary    stayed_quiet          Nothing changed since the last summary.
```

## How it works

```mermaid
flowchart LR
    W[GitHub webhook] --> I[(Inbox)]
    T[Due timer] --> I
    A[Your decision] --> I
    I --> K[Worker]
    K -->|one model call| K
    K --> Q[Stay quiet]
    K --> D[Draft] --> P[You approve] --> A
    K --> O[(Outbox)] --> G[GitHub]
```

Everything that can wake the agent becomes a row in one Postgres table, the inbox. A worker takes one row, decides, and saves every effect in a single transaction. Comments leave through a second table, the outbox.

| If this happens | Then |
|---|---|
| GitHub delivers a webhook twice | The delivery ID is unique, so the second one is dropped |
| The worker dies after the model call | The saved answer is reused, not paid for again |
| The outbox dies after posting, before saving | The retry finds a hidden marker in the comment and doesn't post again |
| Someone comments while a draft waits | The old draft can no longer be sent |
| An event keeps failing | It stops after 5 attempts and shows in `caretaker status` |

The first three are tested by killing real processes with `SIGKILL` or repeating real deliveries: see [tests/test_crashes.py](tests/test_crashes.py) and [tests/test_ingest.py](tests/test_ingest.py).

## Design decisions

- **Issue text is hostile until proven otherwise.** The worker reads it, so the worker has no GitHub token and refuses to start if given the write token. The model can only pick from four actions, and code checks its answer.
- **Staying quiet is a real outcome.** It is recorded with a reason, so it can be measured later.
- **A person approves every public comment.** Notes to the owner go to one issue they choose, without approval.
- **Each issue has a spending cap,** checked before a model call using the most that call could cost.
- **Plain Postgres instead of a workflow engine.** The inbox, timers and outbox are small enough to read in one sitting, which is the point of this project.

## Run it on your own repo

```bash
cp .env.example .env    # fill it in
docker compose --profile live up --build
```

Point a GitHub webhook at `/webhooks/github` with content type `application/json` and these events: Issues, Issue comments, Workflow runs. The API listens on localhost only, so you need a tunnel. Leave `GITHUB_WRITE_TOKEN` empty to save comments locally instead of posting them.

```bash
docker compose run --rm worker approvals        # drafts waiting for you
docker compose run --rm worker approve 3        # or: reject 3, approve 3 --edit "New text"
docker compose run --rm worker status
```

## Known limits

- The Claude call has been run for real in the evals. Posting to GitHub has only been tested against canned responses.
- A comment could still be posted twice if GitHub accepts it but doesn't list it by the time of the retry.
- Edits to an issue are ignored. Only new issues, new comments and closing count.
- Issues that need investigation are only marked for now.

## Development

```bash
docker compose up -d --wait postgres
uv sync
uv run pytest
```
