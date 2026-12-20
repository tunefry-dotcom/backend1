-- Admin-editable referral commission percentage (secret-admin "Refer & Earn").
-- Single-row settings table, same pattern as fx_rate_settings (0011).
-- Additive and idempotent; run once in the Supabase SQL editor.
-- The app degrades gracefully if this has not been applied yet: referrals/settings.py
-- falls back to the original 10%.
--
-- A change applies to commissions credited AFTER it is saved. Existing
-- referral_earnings rows are an immutable audit trail and are never recomputed.
create table if not exists public.referral_settings (
  id             integer primary key,
  commission_pct numeric(5, 2) not null check (commission_pct >= 0 and commission_pct <= 100),
  updated_at     timestamptz not null default now()
);

insert into public.referral_settings (id, commission_pct) values (1, 10)
  on conflict (id) do nothing;

alter table public.referral_settings enable row level security;
-- No policies: service-role only (the API reads/writes with the service key).
