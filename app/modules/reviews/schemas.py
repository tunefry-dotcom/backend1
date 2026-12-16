from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

ReviewKind = Literal["showcase", "quote"]


class ReviewOut(BaseModel):
    """Public shape: what the home page, /reviews and /reviews/{slug} render."""

    slug: str
    kind: ReviewKind
    artist_name: str = ""
    artist_spotify_url: str = ""
    artist_image_url: str = ""
    track_spotify_url: str = ""
    track_name: str = ""
    cover_image_url: str = ""
    genre: str = ""
    city: str = ""
    role: str = ""
    review_text: str = ""
    rating: Optional[int] = None
    video_url: str = ""
    video_content_type: str = ""
    video_duration_s: Optional[int] = None
    published_at: Optional[str] = None
    updated_at: Optional[str] = None


class AdminReviewOut(ReviewOut):
    id: str
    is_published: bool = False
    sort_order: int = 0
    video_key: Optional[str] = None
    cover_image_key: Optional[str] = None
    artist_image_key: Optional[str] = None
    created_at: Optional[str] = None


class SpotifyLookupRequest(BaseModel):
    url: str = Field(min_length=1, max_length=500)
    kind: ReviewKind


class SpotifyLookupResponse(BaseModel):
    kind: str  # "track" | "artist"
    url: str
    name: str
    artist_name: str
    image_url: str


class AdminReviewCreate(BaseModel):
    kind: ReviewKind
    # showcase → Spotify song (track) link; quote → Spotify artist profile link
    spotify_url: str = Field(min_length=1, max_length=500)
    artist_name: str = Field(default="", max_length=99)
    artist_spotify_url: str = Field(default="", max_length=500)
    genre: str = Field(default="", max_length=60)
    city: str = Field(default="", max_length=60)
    role: str = Field(default="", max_length=60)
    review_text: str = Field(default="", max_length=2000)
    rating: Optional[int] = Field(default=None, ge=1, le=5)


class AdminReviewUpdate(BaseModel):
    """Partial update; omitted fields are unchanged. ``spotify_url`` re-fetches
    the image (cover or profile photo) and overwrites it under the same name."""

    spotify_url: Optional[str] = Field(default=None, max_length=500)
    artist_name: Optional[str] = Field(default=None, max_length=99)
    artist_spotify_url: Optional[str] = Field(default=None, max_length=500)
    genre: Optional[str] = Field(default=None, max_length=60)
    city: Optional[str] = Field(default=None, max_length=60)
    role: Optional[str] = Field(default=None, max_length=60)
    review_text: Optional[str] = Field(default=None, max_length=2000)
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    clear_rating: bool = False
    is_published: Optional[bool] = None


class ReorderRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=200)
