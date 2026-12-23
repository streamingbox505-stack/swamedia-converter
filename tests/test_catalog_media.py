import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch
import pytest
from swamedia import policy, pipeline, converter
from swamedia.collector import catalog_records, extract_sources, CATALOG_URL, fetch_catalog
from swamedia.media import direct_ref, direct_file, download_media, cleanup_media, validate_destination
from swamedia.drive import DriveError

HOST = 'https://vz-396d4e2a-816.b-cdn.net/'

class Response:
    def __init__(self, body, status=200, headers=None):
        self.body, self.status_code = body, status
        self.headers = headers or {'Content-Length': str(len(body))}
    def iter_content(self, size):
        yield self.body
    def close(self): pass
    def raise_for_status(self):
        if self.status_code >= 400: raise RuntimeError('HTTP error')

class Session:
    def __init__(self, resources):
        self.resources, self.calls = resources, []
        self.cookies = type('Cookies', (), {'clear': lambda self: None})()
    def get(self, url, **kwargs):
        self.calls.append(url)
        return self.resources[url]

@pytest.mark.parametrize('extension,kind', [('mp4','mp4'), ('avi','avi'), ('m3u8','hls')])
def test_supported_formats_keep_source_kind(extension, kind):
    url = HOST + 'part1.' + extension + '?v=2'
    ref = direct_ref(url)
    assert ref.kind == kind
    assert direct_file(ref).source_kind == kind
    plan = pipeline.plan_item('x', {'type':'movie','video_url':url}, None)
    assert plan['tasks'][0]['source_kind'] == kind
    assert plan['tasks'][0]['source_url'] == url

def test_catalog_namespace_metadata_and_review():
    row = {'id':'../unsafe', 'title':'Test', 'is_series':False, 'is_published':True,
           'dj':'DJ Test', 'genres':['Drama'], 'age_rating':'18+', 'video_url':HOST+'x.mp4'}
    records, stats, warnings = catalog_records([row, row, dict(row, id='hidden', is_published=False)])
    assert len(records) == 1 and stats['duplicates'] == 1 and stats['unpublished'] == 1
    rid, rec = next(iter(records.items()))
    assert '/' not in rid and rid.startswith('exom-')
    assert rec['genre'] == ['Drama'] and rec['dj_dubber'] == 'DJ Test'
    assert policy.classify(rec).status == 'source_regular'
    rec['age_rating'] = ''
    assert policy.classify(rec).status == 'source_regular'

def test_exom_catalog_is_only_discovery_source():
    rows = [{'id':'1','is_series':False,'is_published':True,'age_rating':'16+','title':'Safe'}]
    fetch_page = Mock(side_effect=AssertionError('SwaMedia API must not be called'))
    with patch('swamedia.collector.fetch_catalog', return_value=rows):
        records, *_ = pipeline.discover(fetch_page, kinds=('movie',), catalog_url=CATALOG_URL)
    assert set(records) == {'exom-1'}
    fetch_page.assert_not_called()

def test_stream_url_dedup_and_unknown_host():
    url = HOST+'a.m3u8'
    refs, _ = extract_sources({'video_url':url,'stream_url':url})
    assert len(refs) == 1 and refs[0].kind == 'hls'
    assert direct_ref('https://untrusted.example/a.avi') is None

def test_non_public_address_blocked():
    with patch('swamedia.media.socket.getaddrinfo', return_value=[(2,1,6,'',('127.0.0.1',443))]):
        with pytest.raises(DriveError): validate_destination(HOST+'a.m3u8')

@pytest.mark.parametrize('playlist', [b'#EXTM3U\n#EXTINF:2,\na.ts\n', b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key"\n#EXTINF:2,\na.ts\n#EXT-X-ENDLIST\n'])
def test_hls_live_and_encryption_blocked(tmp_path, playlist):
    dest = str(tmp_path/'source.src')
    with patch('swamedia.media.validate_destination'):
        with pytest.raises(DriveError): download_media(HOST+'a.m3u8',dest,'hls',Session({HOST+'a.m3u8':Response(playlist)}))
    assert not Path(dest+'.hls').exists()

def test_hls_segment_redirect_checked(tmp_path):
    playlist = b'#EXTM3U\n#EXTINF:2,\na.ts\n#EXT-X-ENDLIST\n'
    session = Session({HOST+'a.m3u8':Response(playlist),HOST+'a.ts':Response(b'',302,{'Location':'https://untrusted.example/a.ts'})})
    def guard(url):
        if 'untrusted' in url: raise DriveError('permission','blocked')
    with patch('swamedia.media.validate_destination', side_effect=guard):
        with pytest.raises(DriveError): download_media(HOST+'a.m3u8',str(tmp_path/'s.src'),'hls',session)
    assert not any('untrusted' in u for u in session.calls)

def test_avi_signature_and_download(tmp_path):
    body = b'RIFF'+b'\0'*4+b'AVI '+b'fixture'
    dest = str(tmp_path/'s.src')
    with patch('swamedia.media.validate_destination'):
        download_media(HOST+'a.avi',dest,'avi',Session({HOST+'a.avi':Response(body,headers={'Content-Type':'video/x-msvideo'})}))
    assert Path(dest).read_bytes() == body

def test_finite_hls_converts_to_mp4(tmp_path):
    if not shutil.which('ffmpeg'): pytest.skip('ffmpeg required')
    source = tmp_path/'fixture'; source.mkdir()
    subprocess.run(['ffmpeg','-y','-v','error','-f','lavfi','-i','testsrc2=size=64x64:rate=10','-t','2',
                    '-c:v','libx264','-threads','1','-pix_fmt','yuv420p','-f','hls','-hls_time','1',str(source/'index.m3u8')],check=True)
    resources = {HOST+p.name:Response(p.read_bytes()) for p in source.iterdir()}
    resources[HOST+'master.m3u8'] = Response(b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000\nindex.m3u8\n')
    dest = str(tmp_path/'s.src')
    with patch('swamedia.media.validate_destination'):
        download_media(HOST+'master.m3u8',dest,'hls',Session(resources))
    assert HOST not in Path(dest).read_text()
    result = converter.convert(dest,str(tmp_path/'out.mp4'))
    assert result['duration'] > 1 and result['size'] > 0
    cleanup_media(dest)
    assert not Path(dest+'.hls').exists()

def test_catalog_url_exact_and_redirect_rejected():
    session = Session({CATALOG_URL:Response(b'',302,{'Location':HOST+'catalog.json'})})
    with patch('swamedia.media.validate_destination'):
        with pytest.raises(ValueError): fetch_catalog(CATALOG_URL,session)
    with pytest.raises(ValueError): fetch_catalog('https://untrusted.example/app_catalog.json',session)
