from unittest.mock import Mock, patch
import pytest
from swamedia import jambo, pipeline, policy
from swamedia.cli import auto_approvals
from swamedia.media import direct_ref

HOST = 'https://uploadzote.online/hls/'

class Response:
    def __init__(self, data=None, status=200, headers=None):
        self.data, self.status_code, self.headers = data, status, headers or {}
    def json(self):
        return self.data
    def close(self):
        pass

def client(responses):
    session = Mock()
    session.get.side_effect = responses
    sleep = Mock()
    return jambo.JamboClient(session=session, sleep=sleep, clock=lambda: 0), session, sleep


def movie(i='1', **kw):
    return {'movie_id': i, 'video_id': 'mv-' + i, 'title': 'Test', 'published': True,
            'external_video_url': HOST + i + '.mp4', **kw}


def series():
    return {'series_id': 's1', 'title': 'Show', 'episode_count': 3, 'published': True}


def ep(i, **kw):
    return {'episode_id': str(i), 'video_id': 'ep-' + str(i), 'published': True,
            'season_number': 1, 'episode_number': i, **kw}


def test_all_pages_and_movie_does_not_call_playback():
    c, session, sleep = client([Response({'success': True, 'total_count': 51, 'movies': [movie(str(i)) for i in range(50)]}),
                               Response({'success': True, 'total_count': 51, 'movies': [movie('50')]})])
    records, stats, errors = jambo.collect(c, ('movie',))
    assert len(records) == 51 and not errors
    assert stats[0]['reported_total'] == 51
    assert [call.kwargs['params']['offset'] for call in session.get.call_args_list] == [0, 50]
    for call in session.get.call_args_list:
        assert call.kwargs['headers']['X-Jambo-Version-Code'] == '26'
        assert call.kwargs['allow_redirects'] is False
        assert call.args[0].endswith('movies.php')
    assert all(call.args[0] >= 0.3 for call in sleep.call_args_list)


def test_unpublished_movies_series_episodes_skipped():
    c, session, _ = client([Response({'success': True, 'total_count': 2, 'movies': [movie(), movie('hidden', published=False)]}),
                           Response({'success': True, 'total_count': 2, 'series': [series(), {**series(), 'series_id': 'hidden', 'published': False}]}),
                           Response({'success': True, 'episodes': [ep(1), ep(2, published=False)]}),
                           Response(status=307, headers={'Location': HOST + '1.m3u8'})])
    records, _, errors = jambo.collect(c)
    assert set(records) == {'jambo-1', 'jambo-s1'} and not errors
    assert len(records['jambo-s1']['episodes']) == 1
    calls = session.get.call_args_list
    assert calls[2].kwargs['params'] == {'series_id': 's1'}
    assert calls[3].kwargs['params'] == {'video_id': 'ep-1'}
    plan = pipeline.plan_item('jambo-s1', records['jambo-s1'], None, fetch_details=Mock(side_effect=AssertionError('old API')))
    task = plan['tasks'][0]
    assert (task['season'], task['episode'], task['part'], task['source_kind'], task['status']) == (1, 1, None, 'hls', 'approved')


def test_episode_error_saved_and_next_episode_continues():
    c, _, _ = client([Response({'success': True, 'total_count': 1, 'series': [series()]}),
                      Response({'success': True, 'episodes': [ep(1), ep(2)]}),
                      Response({'success': False, 'error': 'unavailable'}),
                      Response(status=307, headers={'Location': HOST + '2.m3u8'})])
    records, _, errors = jambo.collect(c, ('series',))
    assert records['jambo-s1']['episodes'][0]['episode_number'] == 2
    assert errors[0]['error'] == {'success': False, 'error': 'unavailable'}


def test_failed_page_continues_to_known_total():
    c, session, _ = client([Response({'success': True, 'total_count': 101, 'movies': [movie('1')]}),
                           Response({'success': False, 'error': 'try_later'}),
                           Response({'success': True, 'total_count': 101, 'movies': [movie('101')]})])
    records, _, errors = jambo.collect(c, ('movie',))
    assert set(records) == {'jambo-1', 'jambo-101'} and errors
    assert session.get.call_args_list[-1].kwargs['params']['offset'] == 100


def test_movie_failure_does_not_stop_series():
    c, _, _ = client([Response({'success': False, 'error': 'update_required'}),
                      Response({'success': True, 'total_count': 0, 'series': []})])
    _, stats, errors = jambo.collect(c)
    assert len(stats) == 2 and errors[0]['error']['error'] == 'update_required'


@pytest.mark.parametrize('location', ['', 'http://uploadzote.online/a.m3u8', 'https://evil.test/a.mp4'])
def test_untrusted_playback_rejected(location):
    c, _, _ = client([Response(status=307, headers={'Location': location})])
    assert c.request('playback.php', {'video_id': 'v'}, playback=True) is None
    assert c.errors


def test_cache_and_delay(tmp_path):
    c, session, _ = client([Response({'success': True, 'total_count': 0, 'movies': []})])
    c.cache_dir = tmp_path
    assert c.request('movies.php', {'offset': 0}) == c.request('movies.php', {'offset': 0})
    assert session.get.call_count == 1


def test_jambo_without_rating_allowed_other_providers_unchanged():
    rec = {'type': 'movie', 'title': 'Test', 'published': True, 'source_provider': 'jambo'}
    assert policy.classify(rec).status == 'source_regular'
    assert policy.classify({**rec, 'source_provider': 'other'}).status == 'needs_review'
    assert policy.classify({**rec, 'published': False}).status == 'excluded'
    assert policy.classify({**rec, 'age_rating': '18+'}).status == 'excluded'
    assert policy.classify({**rec, 'is_adult': True}).status == 'excluded'
    assert policy.classify({**rec, 'title': 'XXX Film'}).status == 'excluded'
    approvals, skipped = auto_approvals({'jambo-1': rec}, ['Test'])
    assert not approvals['items'] and skipped == 1


@pytest.mark.parametrize('season,episode,status', [(0, 1, 'approved'), (1, 2, 'approved'), (None, 2, 'needs_review'),
                                                   (1, None, 'needs_review'), (True, 1, 'needs_review'), (1, -1, 'needs_review')])
def test_numbers_never_invented(season, episode, status):
    rec = {'id': 'jambo-s1', 'type': 'series', 'source_provider': 'jambo',
           'episodes': [{'video_id': 'v', 'videoUrl': HOST + 'v.m3u8', 'seasonNumber': season, 'episodeNumber': episode}]}
    assert pipeline.plan_item('jambo-s1', rec, None)['tasks'][0]['status'] == status


def test_stable_id_and_resume_for_refreshed_signed_url():
    rec = {**movie(), 'id': 'jambo-1', 'type': 'movie', 'source_provider': 'jambo'}
    one = pipeline.plan_item('jambo-1', rec, None)['tasks'][0]
    two = pipeline.plan_item('jambo-1', {**rec, 'external_video_url': rec['external_video_url'] + '?token=new'}, None)['tasks'][0]
    assert one['key'] == two['key'] and one['resume_key'] == two['resume_key']


def test_manifest_keeps_existing_and_only_ready_jambo():
    rec = {**movie(), 'id': 'jambo-1', 'type': 'movie', 'source_provider': 'jambo', 'dj_dubber': ''}
    task = pipeline.plan_item('jambo-1', rec, None)['tasks'][0]
    previous = {'items': {'exom-old': {'title': 'Existing', 'type': 'movie', 'episodes': [{'media_id': 'old', 'path': 'old.mp4'}]}}}
    task.update(status='uploaded', ready=True)
    result = pipeline.build_serving({'jambo-1': rec}, {'jambo-1'}, {task['key']: task}, previous)
    assert result['items']['exom-old'] == previous['items']['exom-old']
    item = result['items']['jambo-1']
    assert item['source'] == 'JAMBO MOVIES'
    assert item['episodes'][0]['path'].startswith('videos/swamedia/jambo-1/')
    assert len(item['episodes'][0]['media_id']) == 16
    task.update(ready=False, status='failed')
    assert 'jambo-1' not in pipeline.build_serving({'jambo-1': rec}, {'jambo-1'}, {task['key']: task}, previous)['items']


def test_discover_jambo_only_does_not_fetch_exom_or_old_api():
    c, _, _ = client([Response({'success': True, 'total_count': 1, 'movies': [movie()]})])
    with patch('swamedia.collector.fetch_catalog', side_effect=AssertionError('Exom not requested')):
        records, _, _, _, _ = pipeline.discover(Mock(side_effect=AssertionError('old API')), kinds=('movie',), sources='jambo', jambo_client=c)
    assert set(records) == {'jambo-1'}


def test_jambo_hosts_allowlisted_unknown_hosts_rejected():
    assert direct_ref('https://storage.djmalogo.com/movie/x.mp4').kind == 'mp4'
    assert direct_ref(HOST + 'x/master.m3u8').kind == 'hls'
    assert direct_ref('https://unknown.invalid/video.mp4') is None
