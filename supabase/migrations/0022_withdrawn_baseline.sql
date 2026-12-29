-- Money withdrawn BEFORE the in-app payout list existed (legacy system).
--
-- total_withdrawn used to be a counter bumped at mark-paid time. One missed bump
-- (2026-12-16) handed already-paid money back as available. With this column the
-- app derives it on every recompute instead:
--     total_withdrawn = withdrawn_baseline + sum(paid withdrawal_requests)
--
-- NULL = "not derivable, keep using the stored total_withdrawn": rows whose paid
-- requests exceed their recorded total (two accounts on 2026-12-29).
--
-- Changes no existing column. Safe to re-run: the fill only happens the first
-- time, because re-deriving later would bake in any drift. The app keeps its old
-- behaviour until this is run.

do $$
begin
  if not exists (
    select 1 from information_schema.columns
    where table_schema = 'public' and table_name = 'artist_balances'
      and column_name = 'withdrawn_baseline'
  ) then
    -- default 0: a wallet created from now on has no legacy withdrawals.
    alter table public.artist_balances
      add column withdrawn_baseline numeric(20,10) default 0;

    update public.artist_balances b
    set withdrawn_baseline = case
          when b.total_withdrawn - p.paid >= -0.01
          then greatest(0, b.total_withdrawn - p.paid)
        end
    from (
      select a.user_email, coalesce(sum(w.amount), 0) as paid
      from public.artist_balances a
      left join public.withdrawal_requests w
        on lower(w.user_email) = lower(a.user_email) and w.status = 'paid'
      group by a.user_email
    ) p
    where p.user_email = b.user_email;
  end if;
end $$;
