-- One row per GitHub issue the agent is looking after.
create table work_items (
    id               bigint generated always as identity primary key,
    repo             text not null,
    issue_number     integer not null,
    title            text not null,
    body             text not null default '',
    reporter         text not null,
    state            text not null default 'new' check (state in (
                         'new', 'quiet', 'awaiting_approval', 'awaiting_reporter',
                         'needs_investigation', 'over_budget', 'stale', 'closed')),
    type             text,
    priority         text,
    duplicate_of     integer,
    thread           jsonb not null default '[]',
    nudges           integer not null default 0,
    spent_usd        numeric(10, 6) not null default 0,
    last_activity_at timestamptz not null,
    unique (repo, issue_number)
);

-- Everything that can wake the agent lands here first. dedupe_key makes repeats harmless.
-- happened_at uses the app clock (which replay can speed up). Leases and retries use real time.
create table inbox (
    id          bigint generated always as identity primary key,
    dedupe_key  text not null unique,
    repo        text not null,
    subject     text not null,
    kind        text not null,
    payload     jsonb not null,
    happened_at timestamptz not null,
    status      text not null default 'pending' check (status in ('pending', 'done', 'dead')),
    outcome     text,
    reason      text,
    attempts    integer not null default 0,
    retry_at    timestamptz not null default now(),
    lease_token uuid,
    lease_until timestamptz,
    last_error  text
);
create index inbox_pending on inbox (subject, id) where status = 'pending';

-- A saved model answer. After a crash the event is retried without paying for it twice.
create table model_calls (
    key       text primary key,
    inbox_id  bigint not null references inbox,
    answer    jsonb,
    error     text,
    cost_usd  numeric(10, 6) not null
);

create table timers (
    id           bigint generated always as identity primary key,
    key          text not null unique,
    repo         text not null,
    work_item_id bigint references work_items,
    kind         text not null check (kind in ('follow_up', 'weekly_summary')),
    due_at       timestamptz not null,
    status       text not null default 'waiting' check (status in ('waiting', 'fired', 'cancelled'))
);
create index timers_waiting on timers (due_at) where status = 'waiting';

create table approvals (
    id           bigint generated always as identity primary key,
    inbox_id     bigint not null unique references inbox,
    work_item_id bigint not null references work_items,
    purpose      text not null check (purpose in ('question', 'reply', 'nudge')),
    draft        text not null,
    reason       text not null,
    status       text not null default 'pending'
                 check (status in ('pending', 'approved', 'rejected', 'superseded')),
    created_at   timestamptz not null
);

-- The only path to GitHub. The marker is hidden in the comment, so a retry can find it.
create table outbox (
    id           bigint generated always as identity primary key,
    key          text not null unique,
    marker       uuid not null unique default gen_random_uuid(),
    repo         text not null,
    issue_number integer not null,
    work_item_id bigint references work_items,
    purpose      text not null check (purpose in ('question', 'reply', 'nudge', 'note')),
    body         text not null,
    created_at   timestamptz not null,
    status       text not null default 'pending'
                 check (status in ('pending', 'sent', 'cancelled', 'dead')),
    attempts     integer not null default 0,
    retry_at     timestamptz not null default now(),
    lease_token  uuid,
    lease_until  timestamptz,
    comment_id   text,
    last_error   text
);

-- Notes the agent keeps about a repo.
create table memory (
    repo  text not null,
    key   text not null,
    value jsonb not null,
    primary key (repo, key)
);
