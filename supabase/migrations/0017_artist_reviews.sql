-- Artist reviews of Tunefry, managed from Secret Panel → Master Home.
--
-- Additive only: one new table, nothing existing is altered. Idempotent.
-- All writes happen via the service-role client (RLS denies anon/auth writes).
--
-- kind = 'showcase' → "Our Artists & Projects" flip card: Spotify track cover,
--        genre + city, testimonial video (video_key), short quote/transcript.
-- kind = 'quote'    → "Trusted by thousands" card: review text, artist name
--        linked to their Spotify profile, profile photo (artist_image_key).
--
-- slug is "{artist}-tunefry-review" (SEO), fixed once created, and is also the
-- R2 file stem: reviews/{slug}.mp4, reviews/{slug}.jpg,
-- reviews/{slug}-spotify-profile.jpg. Every review has its own public page at
-- https://www.tunefry.com/reviews/{slug}.

CREATE TABLE IF NOT EXISTS public.artist_reviews (
  id                 UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
  kind               TEXT        NOT NULL CHECK (kind IN ('showcase', 'quote')),
  slug               TEXT        NOT NULL,
  is_published       BOOLEAN     NOT NULL DEFAULT false,
  sort_order         INTEGER     NOT NULL DEFAULT 0,
  artist_name        TEXT        NOT NULL DEFAULT '',
  artist_spotify_url TEXT        NOT NULL DEFAULT '',
  artist_image_key   TEXT        NULL,
  track_spotify_url  TEXT        NOT NULL DEFAULT '',
  track_name         TEXT        NOT NULL DEFAULT '',
  cover_image_key    TEXT        NULL,
  genre              TEXT        NOT NULL DEFAULT '',
  city               TEXT        NOT NULL DEFAULT '',
  role               TEXT        NOT NULL DEFAULT '',
  review_text        TEXT        NOT NULL DEFAULT '',
  rating             SMALLINT    NULL CHECK (rating IS NULL OR rating BETWEEN 1 AND 5),
  video_key          TEXT        NULL,
  video_content_type TEXT        NULL,
  video_duration_s   INTEGER     NULL,
  published_at       TIMESTAMPTZ NULL,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS artist_reviews_slug_idx
  ON public.artist_reviews (slug);

-- Public listing per section, in admin-chosen order.
CREATE INDEX IF NOT EXISTS artist_reviews_listing_idx
  ON public.artist_reviews (kind, is_published, sort_order);

ALTER TABLE public.artist_reviews ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS artist_reviews_read_published ON public.artist_reviews;
CREATE POLICY artist_reviews_read_published ON public.artist_reviews
  FOR SELECT TO anon, authenticated
  USING (is_published = true);
