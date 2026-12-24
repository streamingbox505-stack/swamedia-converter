"""EXOM episode metadata must reach planning, resuming and serving unchanged."""
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch
import pytest
from swamedia import pipeline, policy

HOST = 'https://vz-396d4e2a-816.b-cdn.net/'


def episode(n=1, season=1, **changes):
    return dict({'videoUrl': HOST+f'video-{season}-{n}/playlist.m3u8',
                 'seasonNumber': season, 'episodeNumber': n, 'title': 'Sehemu ya 73'}, **changes)


def record(episodes):
    return {'id': 'exom-series_test', 'type': 'series', 'title': 'Test',
            'source_provider': 'exom_catalog', 'video_url': HOST+'parent/playlist.m3u8',
            'episodes': episodes}


def plan(episodes):
    rec = record(episodes)
    details = Mock(side_effect=AssertionError('EXOM must not call old details API'))
    result = pipeline.plan_item(rec['id'], rec, None, fetch_details=details)
    details.assert_not_called()
    return result


def test_all_episode_urls_and_explicit_numbers_not_title_or_parent():
    episodes = [episode(2, 1), episode(1, 2), episode(1, 1)]
    tasks = plan(episodes)['tasks']
    assert [(t['season'], t['episode']) for t in tasks] == [(1, 1), (1, 2), (2, 1)]
    assert {t['source_url'] for t in tasks} == {e['videoUrl'] for e in episodes}
    assert all(t['status'] == 'approved' and t['source_kind'] == 'hls' for t in tasks)
    assert len(tasks) == 3


def test_streamurl_fallback_and_duplicate_url_alias_not_extra_task():
    ep = episode(videoUrl='', streamUrl=HOST+'fallback/playlist.m3u8')
    tasks = plan([ep])['tasks']
    assert len(tasks) == 1 and tasks[0]['source_url'] == ep['streamUrl']
    ep['videoUrl'] = ep['streamUrl']
    assert len(plan([ep])['tasks']) == 1


@pytest.mark.parametrize('changes', [{'episodeNumber': None}, {'episodeNumber': 'bad'},
    {'episodeNumber': 0}, {'episodeNumber': True}, {'episodeNumber': 1.5},
    {'seasonNumber': None}, {'seasonNumber': -1}])
def test_bad_numbers_need_review_without_guessing_from_title(changes):
    task = plan([episode(**changes)])['tasks'][0]
    assert task['status'] == 'needs_review'
    assert task['review_reason'] == 'catalog_episode_missing_or_invalid_number'


def test_string_numbers_and_special_season_zero():
    task = plan([episode('12', '0')])['tasks'][0]
    assert (task['season'], task['episode'], task['status']) == (0, 12, 'approved')


def test_duplicate_numbers_with_different_sources_need_review():
    result = plan([episode(), episode(videoUrl=HOST+'other/playlist.m3u8')])
    assert len(result['conflicts']) == 1
    assert all(t['status'] == 'needs_review' for t in result['tasks'])


def test_same_source_with_different_numbers_needs_review():
    task = plan([episode(), episode(2, videoUrl=episode()['videoUrl'])])['tasks'][0]
    assert task['status'] == 'needs_review'
    assert task['review_reason'] == 'catalog_source_multiple_episode_numbers'


def test_invalid_sources_do_not_fall_back_to_parent():
    result = plan([episode(videoUrl='https://untrusted.example/playlist.m3u8'),
                   episode(2, videoUrl=''), None])
    assert result['tasks'] == []
    assert {i['type'] for i in result['issues']} >= {'unsupported_source', 'catalog_episode_missing_source', 'invalid_catalog_episode'}


def test_movie_behavior_unchanged():
    rec = dict(record([episode()]), type='movie')
    tasks = pipeline.plan_item(rec['id'], rec, None)['tasks']
    assert len(tasks) == 1 and tasks[0]['source_url'] == rec['video_url']
    assert tasks[0]['status'] == 'approved' and tasks[0]['episode'] is None


class Store:
    repo = 'owner/test'
    def __init__(self, tasks):
        self.data = {pipeline.STATE_PATH: {'tasks': deepcopy(tasks)}}
    def ensure_private(self): pass
    def load_json(self, path, default): return deepcopy(self.data.get(path, default))
    def list_files(self, prefix): return []
    def commit(self, videos, jsons, msg, deletes=()):
        self.data.update(deepcopy(jsons))
    def verify_remote(self, path, size): return True


def run(tmp_path, existing):
    rec = record([episode(), episode(2)])
    store = Store(existing)
    approvals = {'items': [{'id': rec['id'], 'source_version': policy.source_version(rec),
                            'approved_by': 'owner', 'approved_at': 'test'}]}
    def download(url, dest, kind): Path(dest).write_bytes(b'fixture')
    def convert(src, dst): Path(dst).write_bytes(b'converted'); return {'size': 9}
    with patch.object(pipeline, 'download_media', side_effect=download), \
         patch.object(pipeline, 'convert', side_effect=convert):
        report = pipeline.run_convert(store, None, {rec['id']: rec}, approvals, str(tmp_path),
                                      enabled=True, max_files=10)
    return store, report


def test_old_playlist_review_replanned_converted_and_published(tmp_path):
    old = plan([episode()])['tasks'][0]
    old.update(status='needs_review', review_reason='no_explicit_number', season=None, episode=None)
    store, report = run(tmp_path, {old['key']: old})
    assert report['processed'] == report['uploaded'] == report['ready'] == 2
    serving = store.data[pipeline.SERVING_PATH]['items'][old['item_id']]['episodes']
    assert [(e['season'], e['episode']) for e in serving] == [(1, 1), (1, 2)]


@pytest.mark.parametrize('status,changes', [('uploaded', {'ready': True, 'repo': 'owner/old'}),
    ('failed', {'blocked': True, 'reason': 'permission'}),
    ('failed', {'next_retry_at': '2099-01-01T00:00:00+00:00'})])
def test_keep_uploaded_progress_blocks_and_cooldowns(tmp_path, status, changes):
    old = plan([episode()])['tasks'][0]
    old.update(status=status, **changes)
    store, report = run(tmp_path, {old['key']: old})
    assert report['processed'] == 1
    current = store.data[pipeline.STATE_PATH]['tasks'][old['key']]
    assert current['status'] == status
    assert all(current[k] == v for k, v in changes.items())
