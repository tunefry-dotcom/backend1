from __future__ import annotations

import re

from pydantic import BaseModel, computed_field, field_validator

_YT_ID_RE = re.compile(
    r'(?:youtu\.be/|youtube\.com/(?:watch\?.*?v=|shorts/|embed/))([A-Za-z0-9_-]{11})'
)


def _extract_yt_id(s: str) -> str:
    """Return the 11-char video ID from a full YouTube URL or a bare ID."""
    m = _YT_ID_RE.search(s)
    if m:
        return m.group(1)
    if re.fullmatch(r'[A-Za-z0-9_-]{11}', s.strip()):
        return s.strip()
    return ""


class ArtistCard(BaseModel):
    name: str = ""
    image_url: str = ""
    genre: str = ""
    city: str = ""
    yt_video_id: str = ""


class YTTestimonial(BaseModel):
    video_id: str = ""
    title: str = ""
    channel: str = ""

    @computed_field
    @property
    def thumbnail_url(self) -> str:
        vid = _extract_yt_id(self.video_id)
        return f"https://img.youtube.com/vi/{vid}/mqdefault.jpg" if vid else ""


class HeroCard(BaseModel):
    """The "Sample - Now Playing" card in the public home hero. Free text on purpose
    (e.g. total_streams "230K"); the defaults are what the site showed before this
    was editable."""

    song_title: str = "Midnight Frequencies"
    artist_name: str = "Krantiveer"
    platform_label: str = "Spotify"
    total_streams: str = "230K"
    revenue: str = "\u20b918,300"


class SiteNumbers(BaseModel):
    """Headline counts quoted across the public site, login and signup."""

    platforms: str = "100+"
    artists: str = "3K+"


class HomeContent(BaseModel):
    artists: list[ArtistCard] = []
    yt_testimonials: list[YTTestimonial] = []
    trending_links: list[str] = []
    latest_release_link: str | None = None
    popular_artist_links: list[str] = []
    top_hits_links: list[str] = []
    hero_card: HeroCard = HeroCard()
    site_numbers: SiteNumbers = SiteNumbers()

    @field_validator("hero_card", "site_numbers", mode="before")
    @classmethod
    def _null_or_empty_means_defaults(cls, v, info):
        # Un-migrated / freshly migrated rows hold NULL or {}: serve the defaults.
        if not v:
            return HeroCard() if info.field_name == "hero_card" else SiteNumbers()
        return v
