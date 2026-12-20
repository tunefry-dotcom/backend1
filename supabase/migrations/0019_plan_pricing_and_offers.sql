-- Admin-editable plan prices + scheduled offer events (secret-admin "Plans & Offers").
-- Additive and idempotent; run once in the Supabase SQL editor.
-- The app degrades gracefully if this has not been applied yet: billing/pricing.py
-- falls back to the prices hardcoded in billing/plans.py and "no offer".

create table if not exists public.plan_pricing (
  plan        text primary key,
  price_inr   integer not null check (price_inr >= 0),
  updated_at  timestamptz not null default now()
);

-- Seed with today's list prices so behaviour is unchanged until an admin edits them.
insert into public.plan_pricing (plan, price_inr) values
  ('free', 0),
  ('single-song', 299),
  ('starter', 999),
  ('single-artist', 1599),
  ('double-artist', 2999),
  ('label', 6999)
on conflict (plan) do nothing;

-- One row per event ("Diwali", "Christmas", ...). `prices` maps plan id -> offer
-- price in whole rupees, e.g. {"label": 6299, "double-artist": 2699}; a plan that
-- is absent is not discounted. The event is live while enabled and
-- starts_at <= now() < ends_at.
create table if not exists public.pricing_offers (
  id          uuid primary key default gen_random_uuid(),
  name        text not null,
  label       text,
  enabled     boolean not null default true,
  starts_at   timestamptz not null,
  ends_at     timestamptz not null,
  prices      jsonb not null default '{}'::jsonb,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  check (ends_at > starts_at)
);

alter table public.plan_pricing   enable row level security;
alter table public.pricing_offers enable row level security;
-- No policies: service-role only (the API reads/writes with the service key).
