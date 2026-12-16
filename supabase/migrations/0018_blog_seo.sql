-- 0018: Tunefry Daily SEO fields.
-- Additive and idempotent: safe to re-run. Until it runs, the API degrades
-- (SEO fields are dropped on write, old slugs don't redirect).

alter table public.blog_posts add column if not exists focus_keyword text;
alter table public.blog_posts add column if not exists meta_description text;
alter table public.blog_posts add column if not exists image_alt text;
-- Slugs a live post used before the admin changed its URL; GET /blog/posts/{old}
-- resolves to the post and the frontend answers with a 301 to the current slug.
alter table public.blog_posts add column if not exists previous_slugs text[] not null default '{}';

do $$
begin
  if not exists (
    select 1 from pg_constraint where conname = 'blog_posts_meta_description_len'
  ) then
    alter table public.blog_posts
      add constraint blog_posts_meta_description_len
      check (meta_description is null or char_length(meta_description) <= 160);
  end if;
end $$;

create index if not exists blog_posts_previous_slugs_idx
  on public.blog_posts using gin (previous_slugs);
