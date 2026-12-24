-- The last trace about each issue, so the next one can link back to it.
create table traces (
    subject     text primary key,
    traceparent text not null
);
