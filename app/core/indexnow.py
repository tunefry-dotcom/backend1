"""IndexNow client: tells Bing, Yandex and others that URLs changed.

Google does not take part in IndexNow; it finds new posts through the sitemap.
"""

from __future__ import annotations

import httpx

from app.core.config import settings

SITE_HOST = "www.tunefry.com"
SITE_URL = f"https://{SITE_HOST}"
_ENDPOINT = "https://api.indexnow.org/indexnow"


def submit(urls: list[str]) -> None:
    """Send the URLs in one request. Raises httpx.HTTPError if they are not accepted."""
    res = httpx.post(
        _ENDPOINT,
        json={
            "host": SITE_HOST,
            "key": settings.indexnow_key,
            "keyLocation": f"{SITE_URL}/{settings.indexnow_key}.txt",
            "urlList": urls,
        },
        timeout=10.0,
    )
    res.raise_for_status()
