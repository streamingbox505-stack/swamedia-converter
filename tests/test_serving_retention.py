from copy import deepcopy
from unittest.mock import patch
import json
import pytest
from swamedia import pipeline, cli


def task(rid='10000', **changes):
    return dict({'key': rid+':file', 'item_id':rid, 'status':'uploaded', 'ready':True,
                 'path':f'videos/swamedia/{rid}/file.mp4', 'original_name':'Original EP01.mp4',
                 'season':1, 'episode':1, 'part':None, 'repo':'owner/old'}, **changes)


class Store:
    repo = 'jaynes-studio/movie2'
    def __init__(self, data=None):
        self.data = deepcopy(data or {})
        self.commits = []
    def ensure_private(self): pass
    def load_json(self, path, default): return deepcopy(self.data.get(path, default))
    def list_files(self, prefix): return sorted(p for p in self.data if p.startswith(prefix+'/'))
    def commit(self, videos, jsons, msg, deletes=()):
        assert not videos
        self.commits.append(deepcopy(jsons))
        self.data.update(deepcopy(jsons))
        for p in deletes: self.data.pop(p, None)


def test_uploaded_legacy_recovers_without_catalog_or_approval():
    t=task()
    serving=pipeline.build_serving({}, set(), {t['key']:t})
    assert serving['items']['10000']['episodes'][0]['repo']=='owner/old'
    assert serving['items']['10000']['title']=='Original EP01'


@pytest.mark.parametrize('changes', [{'ready':False}, {'blocked':True}, {'status':'failed'},
                                      {'path':'videos/swamedia/10000/../other.mp4'}])
def test_invalid_or_unfinished_tasks_are_not_published(changes):
    t=task(**changes)
    assert not pipeline.build_serving({},set(),{t['key']:t})['items']


def test_unknown_exom_does_not_bypass_approval():
    t=task('exom-new')
    assert not pipeline.build_serving({},set(),{t['key']:t})['items']


def test_existing_manifest_retained_without_mutation_and_no_duplicates():
    t=task(); old=pipeline.build_serving({},set(),{t['key']:t}); original=deepcopy(old)
    result=pipeline.build_serving({},set(),{t['key']:t},old)
    assert result==old==original
    assert pipeline.build_serving({},set(),{},old)==old
    assert len(result['items']['10000']['episodes'])==1


def test_explicit_exclusion_or_block_removes_published_episode():
    t=task(); old=pipeline.build_serving({},set(),{t['key']:t})
    assert not pipeline.build_serving({'10000':{'type':'movie','is_adult':True}},set(),{t['key']:t},old)['items']
    assert not pipeline.build_serving({},set(),{t['key']:task(blocked=True)},old)['items']


def test_restore_combines_10_and_20_shards_without_altering_state():
    t=task(); u=task('20000', repo=None)
    store=Store({pipeline.STATE_PATH:{'tasks':{t['key']:t}},
                 pipeline.shard_path(0,10):{'tasks':{u['key']:u}},
                 pipeline.shard_path(0,20):{'tasks':{t['key']:t}}})
    before=deepcopy(store.data)
    report=pipeline.restore_manifest(store)
    assert report=={'items':2,'episodes':2}
    assert set(store.commits[0])=={pipeline.SERVING_PATH}
    assert all(store.data[k]==v for k,v in before.items())
    assert store.data[pipeline.SERVING_PATH]['items']['20000']['episodes'][0]['repo']==store.repo


def test_merge_and_convert_checkpoint_keep_legacy(tmp_path):
    t=task();store=Store({pipeline.STATE_PATH:{'tasks':{t['key']:t}},
                          pipeline.shard_path(0,20):{'tasks':{}}})
    pipeline.merge_shards(store,{}, {'items':[]})
    assert '10000' in store.data[pipeline.SERVING_PATH]['items']
    pipeline.run_convert(store,None,{}, {'items':[]},str(tmp_path),enabled=True)
    assert '10000' in store.data[pipeline.SERVING_PATH]['items']


@pytest.mark.parametrize('failed',[False,True])
def test_sync_d1_keeps_legacy_even_if_d1_fails(tmp_path,monkeypatch,failed):
    from swamedia import hf_state,d1
    t=task();store=Store({pipeline.STATE_PATH:{'tasks':{t['key']:t}}})
    for k in ('HF_TOKEN','CF_ACCOUNT_ID','D1_DATABASE_ID','CF_API_TOKEN'):monkeypatch.setenv(k,'test')
    def sync(*args,**kwargs):
        if failed:kwargs['failures'].append(('test','failure'))
        return 0
    with patch.object(pipeline,'discover',return_value=({}, {}, [], [], [])), \
         patch.object(cli,'resolve_hf_repos',return_value=(store.repo,[],{})), \
         patch.object(cli,'load_prev_states',return_value=[]), \
         patch.object(hf_state,'HFStore',return_value=store), \
         patch.object(d1,'D1Client'),patch.object(d1,'sync',side_effect=sync):
        args=['--mode','sync-d1','--out',str(tmp_path),'--workdir',str(tmp_path)]
        if failed:
            with pytest.raises(SystemExit):cli.main(args)
        else:cli.main(args)
    assert '10000' in store.data[pipeline.SERVING_PATH]['items']


def test_restore_cli_never_discovers_or_converts(tmp_path,monkeypatch):
    from swamedia import hf_state
    t=task();store=Store({pipeline.STATE_PATH:{'tasks':{t['key']:t}}})
    monkeypatch.setenv('HF_REPO',store.repo)
    monkeypatch.setenv('HF_TOKEN','test')
    with patch.object(hf_state,'HFStore',return_value=store), \
         patch.object(pipeline,'discover',side_effect=AssertionError('no discovery')), \
         patch.object(pipeline,'run_convert',side_effect=AssertionError('no conversion')):
        cli.main(['--mode','restore-manifest','--out',str(tmp_path)])
    assert json.loads((tmp_path/'restore_manifest_report.json').read_text())=={'items':1,'episodes':1}


def test_restore_uses_target_token_without_pool_rotation(tmp_path,monkeypatch):
    from swamedia import hf_state
    store=Store()
    monkeypatch.setenv('HF_REPO',store.repo)
    monkeypatch.setenv('HF_REPOS','owner/old,'+store.repo)
    monkeypatch.setenv('HF_TOKENS','old-test,target-test')
    with patch.object(hf_state,'HFStore',return_value=store) as factory, \
         patch.object(cli,'resolve_hf_repos',side_effect=AssertionError('no rotation')):
        cli.main(['--mode','restore-manifest','--out',str(tmp_path)])
    factory.assert_called_once_with(store.repo,'target-test')
