"""Complete catalog, source access and direct MP4 regression tests (offline)."""
import copy, json, shutil
import pytest
from swamedia import collector as c, pipeline as p, media, policy, state, d1
from test_all import FakeStore


class NoDrive:
    def __getattr__(self, name):
        raise AssertionError('Direct MP4 must not use Drive')


def detail(count=19, kind='series', part=False):
    return {'success': True, 'movie': {'id': 25056, 'type': kind, 'title': 'Test', 'dj': 'DJ X',
        'age_rating': '16+', 'can_access': True, 'ep_count': 0, 'parts_count': 0,
        'seasons': [{'season_num': 1, 'label': 'Season 1', 'episodes': [
            {'ep_num': i, 'title': f'{"Part" if part else "Episode"} {i}',
             'play_url_2': f'https://swamedia.co.tz/media/ep{i}.mp4',
             'download_url': f'https://swamedia.co.tz/media/ep{i}.mp4', 'is_free': True, 'duration_min': 45}
            for i in range(1,count+1)]}], 'parts': []}}


def record(data):
    return c.normalize_record({**data['movie'], '_details': data})


def test_19_episodes_complete_with_metadata():
    data=detail(); rec=record(data); plan=p.plan_item('25056', rec, NoDrive())
    assert [t['episode'] for t in plan['tasks']] == list(range(1,20))
    assert all(t['status']=='approved' and t['season_label']=='Season 1' and t['duration_min']==45 for t in plan['tasks'])
    cat=c.build_catalog({'25056': rec})['items']['25056']
    assert len(cat['entries'])==19 and cat['entries'][18]['sources']['download_url'].endswith('ep19.mp4')
    tasks={t['key']:{**t,'ready':True} for t in plan['tasks']}
    eps=p.build_serving({'25056':rec},{'25056'},tasks)['items']['25056']['episodes']
    assert len(eps)==19 and eps[18]['title']=='Episode 19' and 'sources' not in eps[0]


def test_movie_zero_counts_has_both_parts():
    data=detail(2,'movie',True); plan=p.plan_item('19377', record(data), NoDrive())
    assert [t['part'] for t in plan['tasks']]==[1,2]
    assert all(t['episode'] is None and t['status']=='approved' for t in plan['tasks'])


def test_parts_array_is_included():
    data=detail(0,'movie'); data['movie']['parts']=[{'ep_num':1,'title':'Part 1','video_url':'https://swamedia.co.tz/p1.mp4'}]
    assert p.plan_item('1',record(data),NoDrive())['tasks'][0]['part']==1


def test_empty_and_unsupported_entries_never_fallback():
    data=detail(2); data['movie']['video_url']='https://swamedia.co.tz/first.mp4'
    for e in data['movie']['seasons'][0]['episodes']:
        e['play_url_2']=e['download_url']='https://example.com/unsupported'
    plan=p.plan_item('1',record(data),NoDrive())
    assert not plan['tasks'] and len(c.extract_episode_entries(data))==2
    assert sum(i['type']=='episode_source_unavailable' for i in plan['issues'])==2


def test_fallback_uses_details_not_catalog():
    data=detail(0,'movie'); data['movie']['video_url']='https://swamedia.co.tz/details.mp4'
    rec={**record(data),'video_url':'https://swamedia.co.tz/old.mp4'}
    assert p.plan_item('1',rec,NoDrive())['tasks'][0]['source_url'].endswith('details.mp4')


def test_failed_details_no_fallback():
    rec={'video_url':'https://swamedia.co.tz/old.mp4'}
    plan=p.plan_item('1',rec,NoDrive(),lambda _: {'success':False})
    assert not plan['tasks'] and plan['issues'][0]['type']=='details_unavailable'


@pytest.mark.parametrize('locked',[False,0,'false','0','no'])
def test_explicit_access_denial_keeps_catalog_but_blocks_conversion(locked):
    data=detail(2); data['movie']['can_access']=locked
    assert len(c.build_catalog({'1':record(data)})['items']['1']['entries'])==2
    assert not p.plan_item('1',record(data),NoDrive())['tasks']


def test_bongo_and_details_fetched_for_every_id():
    calls=[]
    def fetch(rid): calls.append(rid); return detail(2,'movie',True)
    recs,*_=p.discover(lambda k,n:{'items':[{'id':1,'type':k}], 'has_more':False}, kinds=('movie',),
        fetch_home=lambda:{'bongo_movies':[{'id':2,'type':'movie'}], 'bongo_series':[{'id':3,'type':'series'}]}, fetch_details=fetch)
    assert calls==['1','2'] and recs['2']['is_bongo'] and recs['1']['dj_dubber']=='DJ X'


def test_items_has_more_and_old_cache_namespace(tmp_path):
    cache=c.PageCache(str(tmp_path)); cache.put('movie',1,{'items':[{'id':1}],'has_more':False})
    assert (tmp_path/'app-v2-movie-1.json').exists()
    recs,stats,_=c.crawl_kind('movie',lambda *_: pytest.fail('cached'), cache)
    assert list(recs)==['1'] and stats['pages']==1


def test_catalog_api_urls():
    assert c.api_url()=='https://swamedia.co.tz/api/app_api.php'
    assert c.api_url('movie',2).endswith('action=movies&page=2')
    assert c.api_url('search',query='a & b').endswith('action=search&q=a+%26+b')


@pytest.mark.parametrize('url',['http://swamedia.co.tz/a.mp4','https://example.com/a.mp4',
    'https://user:pass@swamedia.co.tz/a.mp4','https://swamedia.co.tz:8080/a.mp4','https://swamedia.co.tz/a.html'])
def test_direct_mp4_rejects_unapproved_urls(url):
    assert media.direct_ref(url) is None


def test_allowlisted_host_and_private_address_rejection(monkeypatch):
    monkeypatch.setenv('SWAMEDIA_MP4_HOSTS','cdn.example.com')
    assert media.direct_ref('https://cdn.example.com/a.mp4')
    monkeypatch.setattr(media.socket,'getaddrinfo',lambda *a,**k:[(None,None,None,None,('127.0.0.1',443))])
    with pytest.raises(media.DriveError): media.validate_destination('https://cdn.example.com/a.mp4')


def test_source_version_changes_on_episode_changes():
    rec=record(detail()); changed=copy.deepcopy(rec); changed['seasons'][0]['episodes'][0]['title']='Updated'
    assert policy.source_version(rec)!=policy.source_version(changed)


def test_excluded_fresh_task_cannot_inherit_ready():
    assert state.merge_task({'resume_key':'x','status':'uploaded','ready':True},
        {'resume_key':'x','status':'excluded','ready':False})['ready'] is False


def test_direct_conversion_and_resume(monkeypatch,tmp_path):
    rec=record(detail(2)); records={'1':rec}; approvals={'items':[{'id':'1','source_version':policy.source_version(rec),'approved_by':'owner','approved_at':'now'}]}
    downloads=[]
    def download(url,dest): downloads.append(url); open(dest,'wb').write(b'mock')
    def convert(src,dst): shutil.copyfile(src,dst); return {'duration':45,'size':4}
    monkeypatch.setattr(p,'download_mp4',download); monkeypatch.setattr(p,'convert',convert)
    store=FakeStore()
    rep=p.run_convert(store,NoDrive(),records,approvals,str(tmp_path),enabled=True)
    assert (rep['uploaded'],rep['ready'])==(2,2) and len(downloads)==2
    rep=p.run_convert(store,NoDrive(),records,approvals,str(tmp_path),enabled=True)
    assert rep['processed']==0 and len(downloads)==2
    rec['_details']['movie']['seasons'][0]['episodes'].pop()
    approvals['items'][0]['source_version']=policy.source_version(rec)
    p.run_convert(store,NoDrive(),records,approvals,str(tmp_path),enabled=True)
    assert len(store.json[p.SERVING_PATH]['items']['1']['episodes'])==1


class Response:
    def __init__(self,status=200,headers=None,body=b'\x00\x00\x00\x18ftypisom'+b'0'*24):
        self.status_code=status; self.headers=headers or {'Content-Type':'video/mp4'}; self.body=body
    def iter_content(self,*args): yield self.body
    def close(self): pass

class Session:
    def __init__(self,response): self.response=response; self.cookies=type('Cookies',(),{'clear':lambda self:None})()
    def get(self,*a,**kw): return self.response

@pytest.mark.parametrize('response',[Response(403),Response(headers={'Content-Type':'text/html'}),Response(body=b'not video'),Response(headers={'Content-Type':'video/mp4','Content-Length':'999'})])
def test_download_rejects_errors_html_and_incomplete(monkeypatch,tmp_path,response):
    monkeypatch.setattr(media,'validate_destination',lambda _:None)
    with pytest.raises(media.DriveError): media.download_mp4('https://swamedia.co.tz/a.mp4',str(tmp_path/'v.mp4'),Session(response))
    assert not (tmp_path/'v.mp4').exists()


def test_download_success(monkeypatch,tmp_path):
    monkeypatch.setattr(media,'validate_destination',lambda _:None)
    media.download_mp4('https://swamedia.co.tz/a.mp4',str(tmp_path/'v.mp4'),Session(Response()))
    assert b'ftyp' in (tmp_path/'v.mp4').read_bytes()


def test_d1_does_not_invent_drive_links_for_mp4():
    rec=record(detail(0,'movie')); rec['video_url']='https://swamedia.co.tz/a.mp4'
    sql='\n'.join(d1.build_statements({'1':rec},{'1':policy.classify(rec)},set(),{},'u/private'))
    assert 'drive.google.com' not in sql


def test_d1_revokes_old_ready_rows_for_locked_item():
    rec=record(detail(2)); rec['can_access']=False
    sql='\n'.join(d1.build_statements({'1':rec},{'1':policy.classify(rec)},set(),{},'u/private'))
    assert "UPDATE media SET ready=0, status='needs_review' WHERE item_id='1'" in sql


def test_redirect_destination_checked_before_second_request(monkeypatch,tmp_path):
    checked=[]
    def validate(url):
        checked.append(url)
        if 'example.com' in url: raise media.DriveError('permission','unapproved host')
    monkeypatch.setattr(media,'validate_destination',validate)
    with pytest.raises(media.DriveError):
        media.download_mp4('https://swamedia.co.tz/a.mp4',str(tmp_path/'v.mp4'),
            Session(Response(302,{'Location':'https://example.com/secret.mp4'})))
    assert checked==['https://swamedia.co.tz/a.mp4','https://example.com/secret.mp4']
