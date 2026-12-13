"""Collect movie/series list from app_api.php JSON (pagination, cache, dedupe, allowlist)."""
from __future__ import annotations
import json, os
from urllib.parse import urlparse, parse_qs, unquote, urlencode

from .drive import parse_drive_url, DriveRef
from .media import direct_ref

API_HOST = "swamedia.co.tz"
DRIVE_HOSTS = {"drive.google.com", "docs.google.com", "drive.usercontent.google.com"}
ALLOWED_HOSTS = DRIVE_HOSTS | {API_HOST}
SOURCE_FIELDS = ("video_url", "play_url_1", "play_url_2", "play_url_3", "embed_url", "video_url_2", "watch_url", "source_url", "download_url", "download_url_2", "download_url_3")
WRAP_PARAMS = ("url", "u", "link", "file", "target", "redirect")


def api_url(kind="home", page=1, limit=48, query=""):
    base = f"https://{API_HOST}/api/app_api.php"
    if kind == "home":
        return base
    action = {"movie": "movies", "series": "series", "search": "search"}[kind]
    params = {"action": action, "q": query} if kind == "search" else {"action": action, "page": page}
    return base + "?" + urlencode(params)


def fetch_json(url, session=None):
    """Exact HTTPS app API only; never follow API redirects."""
    u = urlparse(url)
    if (u.scheme != "https" or u.hostname != API_HOST or u.path != "/api/app_api.php"
            or u.username or u.password or u.port not in (None, 443)):
        raise ValueError("URL not allowlisted")
    import requests
    response = (session or requests).get(url, timeout=60, allow_redirects=False,
                                        headers={"User-Agent": "swamedia-converter/1.0"})
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError("API redirect refused")
    return response.json()


class PageCache:
    def __init__(self, directory: str | None):
        self.dir = directory
        if directory:
            os.makedirs(directory, exist_ok=True)

    def get(self, kind, page):
        p = self.dir and os.path.join(self.dir, f"app-v2-{kind}-{page}.json")
        return json.load(open(p, encoding="utf-8")) if p and os.path.exists(p) else None

    def put(self, kind, page, data):
        if self.dir:
            json.dump(data, open(os.path.join(self.dir, f"app-v2-{kind}-{page}.json"), "w", encoding="utf-8"), ensure_ascii=False)


def crawl_kind(kind: str, fetch_page, cache: PageCache | None = None, max_pages: int = 3000):
    """fetch_page(kind, page) -> dict. Stops on empty page / hasMore=false / repeated page; never on `total` alone."""
    cache = cache or PageCache(None)
    recs, warn, sigs = {}, [], set()
    stats = {"kind": kind, "reported_total": None, "pages": 0, "duplicates": 0, "missing_id": 0}
    for page in range(1, max_pages + 1):
        data = cache.get(kind, page)
        if data is None:
            data = fetch_page(kind, page)
            if data.get("success", True):
                cache.put(kind, page, data)
        if not data.get("success", True):
            warn.append(f"{kind}: page {page} success=false"); break
        if data.get("total") is not None:
            stats["reported_total"] = data["total"]
        items = data.get("items", data.get("movies")) or []
        if not items:
            break
        stats["pages"] += 1
        sig = tuple(str(m.get("id")) for m in items)
        if sig in sigs:
            warn.append(f"{kind}: page {page} repeats an earlier page; stopping"); break
        sigs.add(sig)
        for m in items:
            rid = m.get("id")
            if rid in (None, ""):
                stats["missing_id"] += 1; continue
            rid = str(rid)
            if rid in recs:
                stats["duplicates"] += 1
                if recs[rid] != m:
                    warn.append(f"{kind}: id {rid} duplicated with different metadata")
                continue
            recs[rid] = m
        if data.get("has_more", data.get("hasMore")) is False:
            break
    else:
        warn.append(f"{kind}: max_pages reached")
    stats["collected"] = len(recs)
    if stats["reported_total"] is not None and stats["collected"] != stats["reported_total"]:
        warn.append(f"{kind}: collected {stats['collected']} but API reports total {stats['reported_total']} "
                    f"(gap {stats['reported_total'] - stats['collected']}); do NOT claim 'all collected'")
    return recs, stats, warn


def unwrap_url(url: str) -> str:
    """Decode wrapped download_url (?url=...) only when the inner target is allowlisted."""
    u = urlparse(url or "")
    q = parse_qs(u.query)
    for k in WRAP_PARAMS:
        if q.get(k):
            inner = unquote(q[k][0])
            if urlparse(inner).hostname in ALLOWED_HOSTS:
                return inner
    return url or ""


def extract_sources(rec: dict):
    """Returns (drive_refs, unsupported). trailer_url is never read."""
    refs, unsupported, seen = [], [], set()
    for k in SOURCE_FIELDS:
        raw = rec.get(k)
        if not raw:
            continue
        url = unwrap_url(str(raw))
        host = urlparse(url).hostname
        ref = parse_drive_url(url) or direct_ref(url)
        if ref:
            if (ref.kind, ref.id) not in seen:
                seen.add((ref.kind, ref.id)); refs.append(ref)
        elif host != API_HOST:  # own site pages (watch_url) are not media sources
            unsupported.append({"field": k, "host": host or "invalid", "provider": rec.get("source_provider")})
    return refs, unsupported


EP_SOURCE_FIELDS = ("video_url", "video_url_2", "download_url", "download_url_2",
                     "play_url_1", "play_url_2", "play_url_3", "embed_url")


def details_url(item_id):
    return f"https://{API_HOST}/api/app_api.php?" + urlencode({"action": "details", "id": int(item_id)})


def fetch_details_json(item_id, session=None):
    return fetch_json(details_url(item_id), session)


class DetailsCache:
    """Same idea as PageCache, keyed by item id instead of (kind, page)."""
    def __init__(self, directory: str | None):
        self.dir = directory
        if directory:
            os.makedirs(directory, exist_ok=True)

    def get(self, item_id):
        p = self.dir and os.path.join(self.dir, f"details-{item_id}.json")
        return json.load(open(p, encoding="utf-8")) if p and os.path.exists(p) else None

    def put(self, item_id, data):
        if self.dir:
            json.dump(data, open(os.path.join(self.dir, f"details-{item_id}.json"), "w", encoding="utf-8"), ensure_ascii=False)


def _refs_from_record_fields(rec: dict, fields=EP_SOURCE_FIELDS):
    """Like extract_sources() above, but against an arbitrary field set -- used for the
    per-episode/per-part dicts inside an action=details response."""
    refs, unsupported, seen = [], [], set()
    for k in fields:
        raw = rec.get(k)
        if not raw:
            continue
        url = unwrap_url(str(raw))
        host = urlparse(url).hostname
        ref = parse_drive_url(url) or direct_ref(url)
        if ref:
            if (ref.kind, ref.id) not in seen:
                seen.add((ref.kind, ref.id)); refs.append(ref)
        elif host != API_HOST:
            unsupported.append({"field": k, "host": host or "invalid"})
    return refs, unsupported


def access_denied(value):
    return value is False or value == 0 or (isinstance(value, str) and value.lower() in {"false", "0", "no"})


def extract_episode_entries(details):
    """Preserve every entry, even locked entries or entries without supported sources."""
    movie = (details or {}).get("movie") or {}
    out = []
    def add(ep, season, label, kind, number):
        refs, unsupported = _refs_from_record_fields(ep)
        title = ep.get("title") or f"{kind.title()} {number}"
        out.append({"season": season, "season_label": label, "ep_num": ep.get("ep_num", number),
                    "title": title, "entry_kind": "part" if title.lower().startswith("part ") or kind == "part" else "episode",
                    "duration_min": ep.get("duration_min"), "is_free": ep.get("is_free"),
                    "sources": {k: ep.get(k) for k in EP_SOURCE_FIELDS}, "refs": refs, "unsupported": unsupported,
                    "locked": access_denied(movie.get("can_access")) or access_denied(ep.get("can_access"))
                              or bool(ep.get("locked"))})
    for season in movie.get("seasons") or []:
        for i, ep in enumerate(season.get("episodes") or [], 1):
            add(ep, season.get("season_num"), season.get("label"), "episode", i)
    for i, part in enumerate(movie.get("parts") or [], 1):
        add(part, None, None, "part", i)
    return out


def normalize_record(rec):
    return {**rec, "dj_dubber": rec.get("dj_dubber") or rec.get("dj"),
            "image_url": rec.get("image_url") or rec.get("poster_url")}


def build_catalog(records):
    # Owner/server-side only: includes the individual original play/download sources.
    items = {}
    for rid, rec in records.items():
        entries = extract_episode_entries(rec.get("_details"))
        items[rid] = {k: v for k, v in rec.items() if not k.startswith("_")}
        items[rid]["entries"] = [{k: v for k, v in e.items() if k != "refs"} for e in entries]
        items[rid]["details_available"] = bool(rec.get("_details"))
    return {"schema": 1, "items": items}


def folder_conflicts(records: dict) -> list[dict]:
    """Same Drive folder referenced by several items with different title/DJ => review conflict."""
    by = {}
    for rid, rec in records.items():
        for ref in extract_sources(rec)[0]:
            by.setdefault((ref.kind, ref.id), []).append(rid)
    out = []
    for (kind, fid), ids in by.items():
        if len(set(ids)) > 1:
            ids = sorted(set(ids))
            sigs = {(records[i].get("title"), records[i].get("dj_dubber")) for i in ids}
            if len(sigs) > 1:
                out.append({"drive_kind": kind, "drive_id": fid, "item_ids": ids, "reason": "shared_source_different_title_or_dj"})
    return out
