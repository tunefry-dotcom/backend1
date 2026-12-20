-- Admin-editable hero sample card + site-wide numbers (Master Home), and admin-editable
-- plan feature points (Plans & Offers). Additive and idempotent; run once in the
-- Supabase SQL editor.
-- The app degrades gracefully if this has not been applied yet: the home API keeps
-- serving the built-in hero card / numbers, and pricing keeps serving the plan
-- feature lists shipped in the frontend. Saving the new fields before this is run
-- is silently skipped for the new columns only (nothing else is lost).

alter table public.home_content
  add column if not exists hero_card    jsonb default '{}'::jsonb,
  add column if not exists site_numbers jsonb default '{}'::jsonb;

-- NULL = "use the shipped feature list"; a saved list is [{"ck": "green|orange|faded|cross", "text": "..."}].
alter table public.plan_pricing
  add column if not exists feats jsonb;
