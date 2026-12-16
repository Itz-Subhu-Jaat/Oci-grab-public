-- Run once in YOUR Supabase project. Replace every REPLACE_WITH_SHA256
-- with the lowercase SHA-256 hex digest of your own random OPHELIA_DB_TOKEN.
-- Never put the plaintext token in SQL or commit it to Git.
begin;
do $guard$
begin
  if 'REPLACE_WITH_SHA256' !~ '^[0-9a-f]{64}$' then
    raise exception 'Replace all REPLACE_WITH_SHA256 placeholders with your token hash';
  end if;
end
$guard$;
create table public.ophelia_worker_state_v7 (
  id integer primary key check (id = 1),
  version bigint not null default 0,
  owner text,
  lease_until double precision not null default 0,
  state jsonb,
  updated_at timestamptz not null default now()
);
alter table public.ophelia_worker_state_v7 enable row level security;
revoke all on public.ophelia_worker_state_v7 from public, anon, authenticated;
grant select, update on public.ophelia_worker_state_v7 to anon;
create policy ophelia_worker_select on public.ophelia_worker_state_v7
  for select to anon using (
    encode(sha256(convert_to(coalesce(current_setting('request.headers', true)::jsonb->>'x-ophelia-token', ''), 'UTF8')), 'hex') = 'REPLACE_WITH_SHA256'
  );
create policy ophelia_worker_update on public.ophelia_worker_state_v7
  for update to anon using (
    encode(sha256(convert_to(coalesce(current_setting('request.headers', true)::jsonb->>'x-ophelia-token', ''), 'UTF8')), 'hex') = 'REPLACE_WITH_SHA256'
  ) with check (
    id = 1 and encode(sha256(convert_to(coalesce(current_setting('request.headers', true)::jsonb->>'x-ophelia-token', ''), 'UTF8')), 'hex') = 'REPLACE_WITH_SHA256'
  );
insert into public.ophelia_worker_state_v7(id) values (1);
notify pgrst, 'reload schema';
commit;
