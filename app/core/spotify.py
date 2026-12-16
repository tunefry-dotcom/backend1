"""Read public metadata (name, cover / profile photo) for a Spotify link.

No API key: the Web API's client-credentials access for metadata is being
phased out (and dev-mode apps now need Premium), but every public
open.spotify.com page carries Open Graph tags:

  track  → og:title = song, og:description = "Artist · Album · Song · 1987",
           og:image = 640px cover
  artist → og:title = artist name, og:image = 640px profile photo

oEmbed (/oembed?url=…) is the fallback for a track's title + thumbnail.

Only open.spotify.com is ever fetched (and only i.scdn.co / *.spotifycdn.com
images are downloaded), so an admin-supplied URL can't make the server request
arbitrary hosts.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

_TIMEOUT = httpx.Timeout(8.0)
_UA = "Mozilla/5.0 (compatible; TunefryBot/1.0; +https://www.tunefry.com)"
_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
_MAX_IMAGE_BYTES = 2 * 1024 * 1024
_IMAGE_HOSTS = ("i.scdn.co",)
_IMAGE_HOST_SUFFIXES = (".scdn.co", ".spotifycdn.com")


class SpotifyError(Exception):
    """The link isn't a usable Spotify link, or Spotify couldn't be read."""


@dataclass
class SpotifyLink:
    kind: str  # "track" | "artist"
    id: str

    @property
    def url(self) -> str:
        return f"https://open.spotify.com/{self.kind}/{self.id}"


@dataclass
class SpotifyMeta:
    kind: str
    id: str
    url: str
    name: str           # track title or artist name
    artist_name: str    # for a track: the credited artist(s); for an artist: same as name
    image_url: str      # cover (track) or profile photo (artist); may be ""


def parse_spotify_url(raw: str) -> SpotifyLink:
    """Accept open.spotify.com[/intl-xx]/(track|artist)/{id}[?si=…] or spotify:track:{id}."""
    s = (raw or "").strip()
    m = re.fullmatch(r"spotify:(track|artist):([A-Za-z0-9]{22})", s)
    if m:
        return SpotifyLink(m.group(1), m.group(2))
    try:
        u = urlparse(s if "://" in s else f"https://{s}")
    except ValueError as exc:
        raise SpotifyError("That doesn't look like a Spotify link.") from exc
    if (u.hostname or "").lower() != "open.spotify.com":
        raise SpotifyError("Paste an open.spotify.com link.")
    parts = [p for p in u.path.split("/") if p]
    if parts and parts[0].lower().startswith("intl-"):
        parts = parts[1:]
    if len(parts) < 2 or parts[0] not in ("track", "artist") or not _ID_RE.match(parts[1]):
        raise SpotifyError("Paste a Spotify song (track) or artist link.")
    return SpotifyLink(parts[0], parts[1])


def _og(page: str, prop: str) -> str:
    # Spotify renders `<meta property="og:x" content="…"/>`; accept either order.
    m = re.search(
        rf'<meta[^>]+property=["\']og:{re.escape(prop)}["\'][^>]*content=["\']([^"\']*)["\']',
        page,
    ) or re.search(
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]*property=["\']og:{re.escape(prop)}["\']',
        page,
    )
    return html.unescape(m.group(1)).strip() if m else ""


def parse_og_page(link: SpotifyLink, page: str) -> SpotifyMeta:
    """Pure parser for a fetched open.spotify.com page (unit-testable)."""
    title = _og(page, "title")
    desc = _og(page, "description")
    image = _og(page, "image")
    if link.kind == "artist":
        return SpotifyMeta("artist", link.id, link.url, title, title, image)
    # "Rick Astley · Whenever You Need Somebody · Song · 1987"
    artist = desc.split("·")[0].strip() if "·" in desc else ""
    return SpotifyMeta("track", link.id, link.url, title, artist, image)


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    try:
        resp = await client.get(url)
    except httpx.HTTPError as exc:
        raise SpotifyError("Couldn't reach Spotify. Try again in a moment.") from exc
    if resp.status_code == 404:
        raise SpotifyError("Spotify says this link doesn't exist.")
    if resp.status_code >= 400:
        raise SpotifyError(f"Spotify returned HTTP {resp.status_code}.")
    return resp


async def fetch_meta(raw_url: str, expect: str | None = None) -> SpotifyMeta:
    """Fetch name + image for a track or artist link. ``expect`` = "track"|"artist"."""
    link = parse_spotify_url(raw_url)
    if expect and link.kind != expect:
        noun = "song (track)" if expect == "track" else "artist profile"
        raise SpotifyError(f"This needs a Spotify {noun} link.")
    async with httpx.AsyncClient(
        timeout=_TIMEOUT, headers={"User-Agent": _UA}, follow_redirects=False
    ) as client:
        meta = parse_og_page(link, (await _get(client, link.url)).text)
        if link.kind == "track" and (not meta.name or not meta.image_url):
            try:
                o = (await _get(client, f"https://open.spotify.com/oembed?url={link.url}")).json()
                meta.name = meta.name or str(o.get("title") or "")
                meta.image_url = meta.image_url or str(o.get("thumbnail_url") or "")
            except (SpotifyError, ValueError):
                pass
    if not meta.name:
        raise SpotifyError("Couldn't read this link from Spotify.")
    return meta


def _allowed_image_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in _IMAGE_HOSTS or host.endswith(_IMAGE_HOST_SUFFIXES)


async def download_image(url: str) -> tuple[bytes, str]:
    """Download a Spotify CDN image (≤2 MB). Returns (bytes, content_type)."""
    if not url or not _allowed_image_host(url) or not url.startswith("https://"):
        raise SpotifyError("Unexpected image host.")
    async with httpx.AsyncClient(timeout=_TIMEOUT, headers={"User-Agent": _UA}) as client:
        resp = await _get(client, url)
    ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
    if not ctype.startswith("image/"):
        raise SpotifyError("Spotify image wasn't an image.")
    if len(resp.content) > _MAX_IMAGE_BYTES:
        raise SpotifyError("Spotify image too large.")
    return resp.content, ctype
