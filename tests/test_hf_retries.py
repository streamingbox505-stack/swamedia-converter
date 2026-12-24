"""Quota retries must reduce metadata traffic without weakening the public-repo guard."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from swamedia.hf_state import HFStore, PublicRepoError, _hf_call, _retry_delay, repo_usage_bytes


def error(code, headers=None):
    exc = RuntimeError('provider failure')
    exc.response = SimpleNamespace(status_code=code, headers=headers or {})
    return exc


def store(private=True):
    api = Mock()
    api.repo_info.return_value = SimpleNamespace(private=private)
    return HFStore('owner/dataset', 'test-token', api=api), api


def test_reads_reuse_visibility_check(tmp_path):
    s, api = store()
    p = tmp_path / 'state.json'
    p.write_text('{"tasks": {}}')
    api.hf_hub_download.return_value = str(p)
    api.list_repo_files.return_value = ['state/shards/0.json', 'elsewhere.json']
    api.get_paths_info.return_value = [SimpleNamespace(size=42)]
    assert s.load_json('state/tasks.json', {}) == {'tasks': {}}
    assert s.list_files('state/shards') == ['state/shards/0.json']
    assert s.verify_remote('video.mp4', 42)
    assert api.repo_info.call_count == 1


def test_visibility_cache_expires():
    s, api = store()
    with patch('swamedia.hf_state.time.monotonic', side_effect=[10, 69, 70, 70]):
        s.ensure_private()
        s.ensure_private()
        s.ensure_private()
    assert api.repo_info.call_count == 2


def test_public_warning_once_but_opt_in_is_never_cached(monkeypatch, capsys):
    s, api = store(False)
    monkeypatch.setenv('HF_ALLOW_PUBLIC', 'true')
    s.ensure_private()
    s.ensure_private()
    assert capsys.readouterr().err.count('WARNING: HF dataset is PUBLIC') == 1
    monkeypatch.delenv('HF_ALLOW_PUBLIC')
    with pytest.raises(PublicRepoError):
        s.ensure_private()
    assert api.repo_info.call_count == 1


def test_write_refreshes_visibility_and_blocks_newly_public_repo(monkeypatch):
    monkeypatch.delenv('HF_ALLOW_PUBLIC', raising=False)
    s, api = store()
    s.ensure_private()
    api.repo_info.return_value = SimpleNamespace(private=False)
    with pytest.raises(PublicRepoError):
        s.commit([], {}, 'must not write')
    api.create_commit.assert_not_called()
    assert api.repo_info.call_count == 2


def test_commit_retry_rechecks_visibility(monkeypatch):
    monkeypatch.delenv('HF_ALLOW_PUBLIC', raising=False)
    s, api = store()
    api.repo_info.side_effect = [SimpleNamespace(private=True), SimpleNamespace(private=False)]
    api.create_commit.side_effect = error(429)
    with patch('swamedia.hf_state.time.sleep') as pause:
        with pytest.raises(PublicRepoError):
            s.commit([], {}, 'retry')
    assert api.create_commit.call_count == 1
    pause.assert_called_once_with(300)


@pytest.mark.parametrize('code', [409, 412, 429, 500, 502, 503, 504])
def test_transient_failure_retried(code):
    call = Mock(side_effect=[error(code, {'Retry-After': '7'}), 'ok'])
    with patch('swamedia.hf_state.time.sleep') as pause:
        assert _hf_call(call) == 'ok'
    pause.assert_called_once_with(7)
    assert call.call_count == 2


@pytest.mark.parametrize('code', [401, 403, 404])
def test_nontransient_errors_not_retried(code):
    call = Mock(side_effect=error(code))
    with patch('swamedia.hf_state.time.sleep') as pause:
        with pytest.raises(RuntimeError):
            _hf_call(call)
    assert call.call_count == 1
    pause.assert_not_called()


def test_retry_limit_is_six_calls():
    call = Mock(side_effect=error(429))
    with patch('swamedia.hf_state.time.sleep') as pause:
        with pytest.raises(RuntimeError):
            _hf_call(call)
    assert call.call_count == 6
    assert pause.call_count == 5


def test_retry_after_date_and_quota_fallback():
    now = datetime(2026, 12, 24, tzinfo=timezone.utc)
    with patch('swamedia.hf_state.datetime') as clock:
        clock.now.return_value = now
        assert _retry_delay(error(429, {'Retry-After': format_datetime(now + timedelta(seconds=90))}), 0) == 90
    assert _retry_delay(error(429), 0) == 300
    assert _retry_delay(error(429, {'Retry-After': 'invalid'}), 0) == 300
    assert _retry_delay(error(503), 2) == 80


def test_failed_visibility_check_is_not_cached():
    s, api = store()
    api.repo_info.side_effect = [error(403), SimpleNamespace(private=True)]
    with pytest.raises(RuntimeError):
        s.ensure_private()
    s.ensure_private()
    assert api.repo_info.call_count == 2


def test_pool_usage_retries_quota_failure():
    api = Mock()
    api.repo_info.side_effect = [error(429), SimpleNamespace(siblings=[SimpleNamespace(size=12), SimpleNamespace(size=None)])]
    with patch('swamedia.hf_state.time.sleep') as pause:
        assert repo_usage_bytes('owner/dataset', 'test-token', api=api) == 12
    pause.assert_called_once_with(300)


def test_read_operations_retry_quota_failure(tmp_path):
    s, api = store()
    p = tmp_path / 'state.json'
    p.write_text('{"tasks": {}}')
    api.hf_hub_download.side_effect = [error(429), str(p)]
    api.list_repo_files.side_effect = [error(503), ['state/shards/a.json']]
    api.get_paths_info.side_effect = [error(429), [SimpleNamespace(size=42)]]
    with patch('swamedia.hf_state.time.sleep') as pause:
        assert s.load_json('state/tasks.json', {}) == {'tasks': {}}
        assert s.list_files('state/shards') == ['state/shards/a.json']
        assert s.verify_remote('video.mp4', 42)
    assert pause.call_count == 3
    assert api.repo_info.call_count == 1
