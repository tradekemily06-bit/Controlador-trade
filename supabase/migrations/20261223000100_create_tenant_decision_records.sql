-- Controlador-trade: tenant-scoped decision memory.
-- Prepared migration only: do not apply to the hosted project until identity claims,
-- backup/recovery, and deployment configuration have been reviewed and approved.
--
-- Tenant identity is read exclusively from the verified JWT app_metadata claim.
-- Never populate tenant_id from request JSON, query parameters, or user-editable metadata.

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
        tenant_id = (select auth.jwt() -> 'app_metadata' ->> 'tenant_id')
    );

create policy "decision_records_insert_own_tenant"
    on public.decision_records
    for insert
    to authenticated
    with check (
        tenant_id = (select auth.jwt() -> 'app_metadata' ->> 'tenant_id')
    );

create policy "decision_records_update_own_tenant"
    on public.decision_records
    for update
    to authenticated
    using (
        tenant_id = (select auth.jwt() -> 'app_metadata' ->> 'tenant_id')
    )
    with check (
        tenant_id = (select auth.jwt() -> 'app_metadata' ->> 'tenant_id')
    );

comment on table public.decision_records is
    'Tenant-isolated analysis history; does not authorize or execute broker orders.';
