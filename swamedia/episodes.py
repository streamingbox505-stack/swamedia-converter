"""Per-series episode links from SwaMedia detail pages (public cards only; locked/VIP cards are never bypassed)."""
from __future__ import annotations
import re
from html import unescape
from urllib.parse import urlparse, parse_qs, unquote

from .drive import parse_drive_url

API_HOST = "swamedia.co.tz"
_CARD = re.compile(r'episode-card\b')
_EP = re.compile(r'\bEP\s*(\d{1,4})\b|\bEpisode\s*(\d{1,4})\b', re.I)
_HREF = re.compile(r'href="([^"]+)"')


def detail_url(item_id) -> str:
    return f"https://{API_HOST}/details.php?id={int(item_id)}"


def parse_detail_page(html: str) -> list[dict]:
    """Returns [{episode, file_id, resource_key, locked}] in page order. A card without a public Drive
    link is reported as locked=True with file_id None; nothing is guessed for it."""
    out = []
    for chunk in _CARD.split(html or "")[1:]:
        m = _EP.search(chunk)
        if not m:
            continue
        ep = int(m.group(1) or m.group(2))
        ref = None
        for href in _HREF.findall(chunk[:4000]):
            href = unescape(href)
            q = parse_qs(urlparse(href).query)
            target = unquote(q["url"][0]) if q.get("url") else href
            ref = parse_drive_url(target)
            if ref:
                break
        out.append({"episode": ep, "file_id": ref.id if ref else None,
                    "resource_key": ref.resource_key if ref else None, "locked": ref is None})
    return out


def fetch_detail(item_id, session=None) -> list[dict]:
    import requests
    r = (session or requests).get(detail_url(item_id), timeout=60, headers={"User-Agent": "swamedia-converter/1.0"})
    r.raise_for_status()
    return parse_detail_page(r.text)
