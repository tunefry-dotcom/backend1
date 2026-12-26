from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

Category = Literal["artist_journey", "song_release", "informative", "success_story"]
AuthorType = Literal["artist", "tunefry"]
PostStatus = Literal["pending", "approved", "declined"]
CreditPack = Literal["single", "bundle_20"]

# Long-form guides pasted by admins exceed the old 20k cap; one shared limit for every body field.
MAX_BODY_CHARS = 60000

CATEGORY_LABELS: dict[str, str] = {
    "artist_journey": "Artist Journey",
    "song_release": "Song Release",
    "informative": "Informative",
    "success_story": "Success Story",
}


class CategoryOut(BaseModel):
    id: str
    label: str


# --- Publish credits -------------------------------------------------------

class CreditStatus(BaseModel):
    free_article_used: bool
    credits_remaining: int
    can_publish: bool


class CreditOrderRequest(BaseModel):
    pack: CreditPack


class CreditOrderResponse(BaseModel):
    order_id: str
    amount: int
    currency: str
    key_id: str
    pack: CreditPack
    credits: int


class CreditVerifyRequest(BaseModel):
    pack: CreditPack
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


class CreditVerifyResponse(BaseModel):
    credited: bool
    free_article_used: Optional[bool] = None
    credits_remaining: Optional[int] = None
    support_note: Optional[str] = None


# --- Artist submission -------------------------------------------------------

class SubmitArticleRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=MAX_BODY_CHARS)
    category: Category
    cover_image_key: str = Field(min_length=1)


# --- Public-facing post shapes (never expose author_email/original text) ----

class PostSummary(BaseModel):
    id: str
    slug: str
    title: str
    category: Category
    author_type: AuthorType
    author_name: str
    cover_image_key: Optional[str] = None
    excerpt: Optional[str] = None
    is_featured: bool
    is_popular: bool
    published_at: Optional[str] = None
    updated_at: Optional[str] = None


class PostDetail(PostSummary):
    body: str
    cover_image_keys: list[str] = Field(default_factory=list)
    focus_keyword: Optional[str] = None
    meta_description: Optional[str] = None
    image_alt: Optional[str] = None


class PaginatedPosts(BaseModel):
    posts: list[PostSummary]
    total: int
    page: int
    per_page: int
    total_pages: int


# --- Admin ---------------------------------------------------------------

class RewriteRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=MAX_BODY_CHARS)


class RewriteResponse(BaseModel):
    title: str
    body: str


class EnhanceRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=MAX_BODY_CHARS)
    author_name: str = Field(default="", max_length=120)
    focus_keyword: str = Field(default="", max_length=100)
    post_id: Optional[str] = None


class EnhanceResponse(BaseModel):
    title: str
    slug: str
    focus_keyword: str
    meta_description: str
    body: str
    checks: dict[str, bool] = Field(default_factory=dict)


class SlugSuggestion(BaseModel):
    slug: str
    available: bool
    suggestion: str


class SeoFields(BaseModel):
    slug: Optional[str] = Field(default=None, max_length=120)
    focus_keyword: Optional[str] = Field(default=None, max_length=100)
    meta_description: Optional[str] = Field(default=None, max_length=200)
    image_alt: Optional[str] = Field(default=None, max_length=200)


class AdminReviewRequest(SeoFields):
    status: Literal["approved", "declined"]
    admin_note: str = Field(default="", max_length=500)
    final_title: Optional[str] = Field(default=None, max_length=200)
    final_body: Optional[str] = Field(default=None, max_length=MAX_BODY_CHARS)
    confirm_slug_change: bool = False


class AdminTunefryPublishRequest(SeoFields):
    final_title: str = Field(min_length=1, max_length=200)
    final_body: str = Field(min_length=1, max_length=MAX_BODY_CHARS)
    category: Category
    cover_image_keys: list[str] = Field(min_length=1, max_length=2)
    publish_at: Optional[datetime] = None  # future time = scheduled post

    @field_validator("publish_at")
    @classmethod
    def _publish_at_is_future(cls, v: Optional[datetime]) -> Optional[datetime]:
        if v is None:
            return None
        if v.tzinfo is None:
            raise ValueError("publish_at must include a UTC offset, e.g. +05:30")
        if v <= datetime.now(timezone.utc):
            raise ValueError("publish_at must be in the future")
        return v


class EditPostRequest(SeoFields):
    final_title: str = Field(min_length=1, max_length=200)
    final_body: str = Field(min_length=1, max_length=MAX_BODY_CHARS)
    category: Category
    cover_image_keys: list[str] = Field(min_length=1, max_length=2)
    confirm_slug_change: bool = False


class AdminFlagsRequest(BaseModel):
    is_featured: Optional[bool] = None
    is_popular: Optional[bool] = None


class AdminPost(BaseModel):
    id: str
    slug: str
    author_type: AuthorType
    author_email: Optional[str] = None
    author_name: str
    category: Category
    status: PostStatus
    original_title: str
    original_body: str
    final_title: Optional[str] = None
    final_body: Optional[str] = None
    cover_image_keys: list[str] = Field(default_factory=list)
    admin_note: str
    is_featured: bool
    is_popular: bool
    focus_keyword: str = ""
    meta_description: str = ""
    image_alt: str = ""
    previous_slugs: list[str] = Field(default_factory=list)
    reviewed_at: Optional[str] = None
    published_at: Optional[str] = None
    updated_at: Optional[str] = None
    created_at: Optional[str] = None
