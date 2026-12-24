# repo-caretaker

An always-on agent that looks after a GitHub repo. It sleeps until something happens, does one short piece of work, and asks before it says anything in public.

> **Status: work in progress.** Everything below works and is tested. With a real model, it reproduced six of six planted bugs in a very small library and made no false claim on six mistaken reports. It has also handled one real issue on a private GitHub repo, from report to approved comment. Results, including the weak ones, are in [caretaker-evals](https://github.com/manojnaiduyandrapu/caretaker-evals).

## Try it

You need Docker. No accounts or API keys.

```bash
docker compose run --rm --build demo
```

This plays two and a half weeks in a small repo in under a minute, through the same code that handles real webhooks. The model's answers are scripted, so the demo shows how the system behaves, not how good the model is.

```
Mon 05 Jan 10:00  tinycache#12   issue_opened            asked_approval   The report has no version or steps to reproduce.
Tue 06 Jan 09:15  tinycache#13   investigation_finished  asked_approval   A test fails because of this. Check that it fails for the right reason.
Wed 07 Jan 14:00  tinycache      ci_finished             stayed_quiet     One failure may be a flake.
Wed 07 Jan 16:00  tinycache      ci_finished             told_maintainer  Two failures in a row is not a flake.
Mon 12 Jan 10:30  tinycache#12   follow_up               asked_approval   The reporter hasn't replied.
Fri 16 Jan 15:00  tinycache      weekly_summary          stayed_quiet     Nothing changed since the last summary.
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
    K --> V[Investigator] -->|runs a test| X[Sandbox]
    V --> I
    K --> O[(Outbox)] --> G[GitHub]
```

Everything that can wake the agent becomes a row in one Postgres table, the inbox. A worker takes one row, decides, and saves every effect in a single transaction. Comments leave through a second table, the outbox.

A clear bug report starts an investigation in a separate process. It is a [LangGraph](https://github.com/langchain-ai/langgraph) loop: read the code, write a test that fails because of the bug, run it in a container. The result comes back through the inbox, and becomes a draft with the test attached.

| If this happens | Then |
|---|---|
| GitHub delivers a webhook twice | The delivery ID is unique, so the second one is dropped |
| The worker dies after the model call | The saved answer is reused, not paid for again |
| The investigator dies halfway | It continues from the step it was on, without paying for finished model calls again |
| You comment while it investigates | It stops before its next step |
| The outbox dies after posting, before saving | The retry finds a hidden marker in the comment and doesn't post again |
| Someone comments while a draft waits | The old draft can no longer be sent |
| An event keeps failing | It stops after 5 attempts and shows in `caretaker status` |

The crashes are tested by killing real processes with `SIGKILL`: see [tests/test_crashes.py](tests/test_crashes.py).

## Design decisions

- **Issue text is hostile until proven otherwise.** The worker and the investigator read it, so neither has a GitHub token, and both refuse to start if given the write token. When sorting an issue, the model can only pick from four actions, and code checks its answer.
- **Code written by the model runs only in a locked container.** It has no network, no secrets, a read-only file system, a user without rights, and limits on time, memory, processes and disk. [tests/test_sandbox.py](tests/test_sandbox.py) tries to break each of these.
- **The model can't just say it reproduced a bug.** Its test has to fail in the sandbox, then fail again in a fresh container. A failing test can still be a wrong test, so you see it before it is posted.
- **Staying quiet is a real outcome.** It is recorded with a reason, so it can be measured later.
- **A person approves every public comment.** Notes to the owner go to one issue they choose, without approval.
- **Each issue has a spending cap,** checked before a model call using the most that call could cost.
- **Plain Postgres for the always-on part.** The inbox, timers and outbox are small enough to read in one sitting, which is the point of this project. LangGraph is used only inside an investigation, where saving every step of a loop is what it does well.

## See what it did

![Dashboard with wake-ups, model cost, outcomes and failed tool calls](docs/dashboard.png)

*This agent's code with a simulated model and issues, on the dashboard from [agent-wakelog](https://github.com/manojnaiduyandrapu/agent-wakelog).*

Every wake-up is recorded as an OpenTelemetry trace. agent-wakelog turns them into this dashboard, a timeline per issue (`wakelog timeline`) and alerts (`wakelog check`). Run its receiver and set `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` for each process. Any other OpenTelemetry backend works too.

Prompts and answers are never put in traces, but the one-sentence reasons and the draft summaries are.

## Run it on your own repo

```bash
cp .env.example .env    # fill it in
docker compose --profile live up --build
```

Point a GitHub webhook at `/webhooks/github` with content type `application/json` and these events: Issues, Issue comments, Workflow runs. The API listens on localhost only, so you need a tunnel. Leave `GITHUB_WRITE_TOKEN` empty to save comments locally instead of posting them.

Open http://localhost:8000 and enter your `CARETAKER_ADMIN_TOKEN` to approve, edit or reject drafts. Or use the command line:

```bash
docker compose run --rm worker approvals        # drafts waiting for you
docker compose run --rm worker approve 3        # or: reject 3, approve 3 --edit "New text"
docker compose run --rm worker status
```

To reproduce bugs, also build a sandbox image from a checkout of your repo (Python packages only) and run the investigator. It starts containers, so it runs on your machine instead of in Compose:

```bash
uv run caretaker sandbox your-name/your-repo ../your-repo    # again whenever the code changes
GITHUB_WRITE_TOKEN= uv run --env-file .env caretaker investigator    # refuses to start with the write token
```

## Known limits

- Real GitHub use so far is one issue and one comment. The webhook for it was delivered by hand, because the API was not reachable from the internet.
- A comment could still be posted twice if GitHub accepts it but doesn't list it by the time of the retry.
- The investigator only sees the first 40 KB of a file and the first 300 files of a repo, and the model is not told when something is cut off. It has no search. It has only been measured on a very small library.
- Edits to an issue are ignored. Only new issues, new comments and closing count.
- The investigator needs access to Docker, which is powerful. The model never gets that access: it can only read files in the container, run one test file, or finish.
- Containers share the machine's kernel. For hostile code at scale, a virtual machine per run would be safer.
- A sandbox image is a snapshot. It has to be rebuilt by hand when the repo changes, and reports name the commit they used.
- Two model calls on one issue at the same moment could pass its spending cap by one call.

## Development

```bash
docker compose up -d --wait postgres
uv sync
uv run pytest    # the sandbox tests start real containers
```
