-- A longer job that tries to reproduce a bug. The worker creates it, the investigator runs it,
-- and the result comes back through the inbox like everything else.
create table investigations (
    id           bigint generated always as identity primary key,
    inbox_id     bigint not null unique references inbox,
    work_item_id bigint not null references work_items,
    status       text not null default 'pending'
                 check (status in ('pending', 'finished', 'reported', 'cancelled')),
    result       jsonb,
    attempts     integer not null default 0,
    retry_at     timestamptz not null default now(),
    lease_token  uuid,
    lease_until  timestamptz,
    last_error   text
);
create index investigations_pending on investigations (id) where status = 'pending';

alter table work_items drop constraint work_items_state_check, add constraint work_items_state_check
    check (state in ('new', 'quiet', 'awaiting_approval', 'awaiting_reporter',
                     'needs_investigation', 'reproduced', 'over_budget', 'stale', 'closed'));
alter table approvals drop constraint approvals_purpose_check, add constraint approvals_purpose_check
    check (purpose in ('question', 'reply', 'nudge', 'report'));
alter table outbox drop constraint outbox_purpose_check, add constraint outbox_purpose_check
    check (purpose in ('question', 'reply', 'nudge', 'note', 'report'));
