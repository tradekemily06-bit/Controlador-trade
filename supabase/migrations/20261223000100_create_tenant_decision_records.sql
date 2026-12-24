-- Controlador-trade: tenant-scoped decision memory.
-- Prepared migration only: do not apply to the hosted project until identity,
-- backup/recovery, and deployment configuration have been reviewed and approved.
--
-- The existing Lovable application scopes user-owned rows with user_id = auth.uid().
-- For the current single-user workspace model, tenant_id is the authenticated
-- Supabase subject (auth.uid()), not a client-supplied or metadata-supplied value.
-- If shared workspaces are introduced later, replace this mapping with a
-- server-managed organization membership model before enabling shared access.

create table if not exists public.decision_records (
    tenant_id text not null,
    decision_id text not null,
    created_at timestamptz not null,
    payload jsonb not null,
    primary key (tenant_id, decision_id),
    constraint decision_records_tenant_id_nonempty check (length(btrim(tenant_id)) > 0),
    constraint decision_records_decision_id_nonempty check (length(btrim(decision_id)) > 0),
    constraint decision_records_payload_object check (jsonb_typeof(payload) = 'object')
);

create index if not exists decision_records_tenant_created_idx
    on public.decision_records (tenant_id, created_at desc);

alter table public.decision_records enable row level security;
alter table public.decision_records force row level security;

revoke all on table public.decision_records from anon, authenticated;
grant select, insert, update on table public.decision_records to authenticated;

create policy "decision_records_select_own_tenant"
    on public.decision_records
    for select
    to authenticated
    using (
        tenant_id = (select auth.uid()::text)
    );

create policy "decision_records_insert_own_tenant"
    on public.decision_records
    for insert
    to authenticated
    with check (
        tenant_id = (select auth.uid()::text)
    );

create policy "decision_records_update_own_tenant"
    on public.decision_records
    for update
    to authenticated
    using (
        tenant_id = (select auth.uid()::text)
    )
    with check (
        tenant_id = (select auth.uid()::text)
    );

comment on table public.decision_records is
    'Tenant-isolated analysis history; does not authorize or execute broker orders.';
