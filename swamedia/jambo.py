"""Published JAMBO metadata and playback redirects; never downloads video here."""
from __future__ import annotations
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse, urljoin
import requests

BASE_URL = "https://dl3.rizio1.com/api/"
HEADERS = {"X-Jambo-Version-Code": "26", "User-Agent": "swamedia-converter/1.0"}


class JamboClient:
    def __init__(self, session=None, cache_dir=None, delay=0.3, sleep=time.sleep, clock=time.monotonic):
        self.session = session or requests.Session()
        self.session.trust_env = False
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.delay, self.sleep, self.clock = max(0.1, delay), sleep, clock
        self.last_request = None
        self.errors = []

    def error(self, endpoint, params, error):
        self.errors.append({"endpoint": endpoint, "params": params, "error": error})

    def request(self, endpoint, params, playback=False):
        key = hashlib.sha256(json.dumps([endpoint, params], sort_keys=True).encode()).hexdigest()
        cache = self.cache_dir / (key + '.json') if self.cache_dir else None
        if cache and cache.exists() and time.time() - cache.stat().st_mtime < 4 * 3600:
            try:
                return json.loads(cache.read_text())
            except (ValueError, OSError):
                pass
        wait = self.delay if self.last_request is None else max(0, self.delay - (self.clock() - self.last_request))
        self.sleep(wait)
        self.last_request = self.clock()
        response = None
        try:
            response = self.session.get(BASE_URL + endpoint, params=params, headers=HEADERS,
                                        timeout=(15, 45), allow_redirects=False)
            if playback and response.status_code in (302, 303, 307, 308):
                value = urljoin(BASE_URL + endpoint, response.headers.get('Location', ''))
                from .media import direct_ref
                if not direct_ref(value):
                    self.error(endpoint, params, {'type': 'unsupported_playback_url'})
                    return None
            else:
                if response.status_code != 200:
                    self.error(endpoint, params, {'http_status': response.status_code})
                    return None
                value = response.json()
                if not isinstance(value, dict) or value.get('success') is not True:
                    self.error(endpoint, params, value)
                    return None
                if playback:
                    self.error(endpoint, params, {'type': 'missing_playback_redirect'})
                    return None
            if cache:
                cache.parent.mkdir(parents=True, exist_ok=True)
                temp = cache.with_suffix('.tmp')
                temp.write_text(json.dumps(value, ensure_ascii=False))
                temp.replace(cache)
            return value
        except (requests.RequestException, ValueError) as error:
            self.error(endpoint, params, {'type': type(error).__name__, 'message': str(error)[:300]})
            return None
        finally:
            if response is not None:
                response.close()

    def pages(self, endpoint, field):
        rows, offset, total = [], 0, None
        while total is None or offset < total:
            data = self.request(endpoint, {'limit': 50, 'offset': offset})
            if data is None:
                if total is None:
                    break
                offset += 50
                continue
            batch = data.get(field)
            if not isinstance(batch, list):
                self.error(endpoint, {'offset': offset}, {'type': 'invalid_list'})
                break
            try:
                total = int(data['total_count'])
                if not 0 <= total <= 100000:
                    raise ValueError('invalid total')
            except (KeyError, ValueError, TypeError):
                self.error(endpoint, {'offset': offset}, {'type': 'invalid_total_count'})
                break
            rows.extend(batch)
            if not batch and offset < total:
                self.error(endpoint, {'offset': offset}, {'type': 'empty_page_before_total'})
            offset += 50
        return rows, total


def _id(value):
    value = str(value) if value is not None else ''
    if not value:
        return None
    return 'jambo-' + (value if re.fullmatch(r'[A-Za-z0-9_-]{1,160}', value)
                       else hashlib.sha256(value.encode()).hexdigest()[:32])


def collect(client=None, kinds=('movie', 'series')):
    client = client or JamboClient()
    records, stats = {}, []
    for kind, endpoint, field, id_field in [('movie', 'movies.php', 'movies', 'movie_id'),
                                            ('series', 'series.php', 'series', 'series_id')]:
        if kind not in kinds:
            continue
        rows, total = client.pages(endpoint, field)
        stat = {'kind': 'jambo_' + kind, 'reported_total': total, 'received': len(rows),
                'collected': 0, 'unpublished': 0, 'duplicates': 0}
        for row in rows:
            if not isinstance(row, dict):
                client.error(endpoint, {}, {'type': 'invalid_item'})
                continue
            if row.get('published') is not True:
                stat['unpublished'] += 1
                continue
            rid = _id(row.get(id_field))
            if rid is None:
                client.error(endpoint, {}, {'type': 'missing_id'})
                continue
            if rid in records:
                stat['duplicates'] += 1
                continue
            rec = {**row, 'id': rid, 'type': kind, 'source_provider': 'jambo',
                   'dj_dubber': row.get('dj') or '', 'genre': row.get('category_name') or row.get('category_id'),
                   'source_url': row.get('external_video_url') or ''}
            if kind == 'movie':
                from .media import direct_ref
                if not direct_ref(rec['source_url']):
                    client.error(endpoint, {id_field: row[id_field]}, {'type': 'missing_or_unsupported_movie_url'})
            else:
                rec['episodes'] = []
                params = {'series_id': row['series_id']}
                data = client.request('episodes.php', params)
                episodes = data.get('episodes') if data else []
                if not isinstance(episodes, list):
                    client.error('episodes.php', params, {'type': 'invalid_episodes'})
                    episodes = []
                for ep in episodes:
                    if not isinstance(ep, dict) or ep.get('published') is not True:
                        continue
                    video_id = ep.get('video_id')
                    if not video_id:
                        client.error('episodes.php', params, {'type': 'missing_video_id', 'episode_id': ep.get('episode_id')})
                        continue
                    url = client.request('playback.php', {'video_id': video_id}, playback=True)
                    if not url:
                        continue
                    rec['episodes'].append({**ep, 'videoUrl': url, 'seasonNumber': ep.get('season_number'),
                                            'episodeNumber': ep.get('episode_number')})
            records[rid] = rec
            stat['collected'] += 1
        stats.append(stat)
    return records, stats, client.errors


def resolve_files(rec):
    """Stable video IDs survive signed URL refreshes; never guess episode numbers."""
    from .media import direct_ref, direct_file
    from .naming import EpisodeInfo
    files, issues, overrides = {}, [], {}
    entries = rec.get('episodes', []) if rec['type'] == 'series' else [rec]
    for entry in entries:
        url = entry.get('videoUrl') or entry.get('external_video_url') or ''
        ref = direct_ref(url)
        if not ref:
            issues.append({'type': 'unsupported_source', 'video_id': entry.get('video_id')})
            continue
        f = direct_file(ref)
        stable = str(entry.get('video_id') or entry.get('episode_id') or rec['id'])
        f.id = 'jambo-video-' + hashlib.sha256(stable.encode()).hexdigest()[:24]
        parsed = urlparse(url)
        f.modified = hashlib.sha256((parsed.scheme + '://' + parsed.netloc + parsed.path).encode()).hexdigest()
        if rec['type'] == 'series':
            # Reject bools, missing/negative numbers rather than inventing season 1.
            def number(value, minimum):
                if isinstance(value, bool) or not re.fullmatch(r'[0-9]+', str(value) if value is not None else ''):
                    return None
                value = int(value)
                return value if value >= minimum else None
            season, episode = number(entry.get('seasonNumber'), 0), number(entry.get('episodeNumber'), 1)
            info = EpisodeInfo(season=season, episode=episode, part=entry.get('part'))
            if season is None or episode is None:
                info.status, info.reason = 'needs_review', 'jambo_missing_episode_numbers'
            if f.id in overrides and overrides[f.id] != info:
                info = EpisodeInfo(status='needs_review', reason='jambo_video_multiple_episode_numbers')
            overrides[f.id] = info
        files.setdefault(f.id, f)
    return list(files.values()), issues, overrides
