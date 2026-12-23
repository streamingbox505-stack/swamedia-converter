"""Exercise discovery in isolation, without network calls or media dependencies."""
import ast
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch
import sys
import pytest


def discovery():
    source = Path(__file__).resolve().parents[1] / 'swamedia' / 'pipeline.py'
    node = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == 'discover')
    ns = {'__name__': 'swamedia.pipeline', '__package__': 'swamedia',
          'policy': SimpleNamespace(classify=lambda rec: SimpleNamespace(status='source_regular')),
          'folder_conflicts': lambda records: {}, 'crawl_kind': Mock(side_effect=AssertionError('SwaMedia must not be called'))}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), 'exec'), ns)
    return ns


@pytest.mark.parametrize('url', [None, 'https://exom-cdn.b-cdn.net/app_catalog.json?custom=1'])
def test_exom_is_only_source(url):
    ns = discovery()
    collector = ModuleType('swamedia.collector')
    collector.CATALOG_URL = 'https://exom-cdn.b-cdn.net/app_catalog.json?v=%00%00%00%00%00%002'
    collector.fetch_catalog = Mock(return_value=[{'id': 'exom-1'}])
    collector.catalog_records = Mock(return_value=({'exom-1': {'title': 'Example'}}, {'items': 1}, []))
    fetch_page = Mock(side_effect=AssertionError('Old API must not be called'))
    with patch.dict(sys.modules, {'swamedia.collector': collector}):
        records, _, _, _, _ = ns['discover'](fetch_page, catalog_url=url)
    assert list(records) == ['exom-1']
    collector.fetch_catalog.assert_called_once_with(url or collector.CATALOG_URL)
    ns['crawl_kind'].assert_not_called()
    fetch_page.assert_not_called()


def test_exom_failure_does_not_fall_back_to_swamedia():
    ns = discovery()
    collector = ModuleType('swamedia.collector')
    collector.CATALOG_URL = 'https://exom-cdn.b-cdn.net/app_catalog.json'
    collector.fetch_catalog = Mock(side_effect=ValueError('Unavailable'))
    collector.catalog_records = Mock()
    fetch_page = Mock()
    with patch.dict(sys.modules, {'swamedia.collector': collector}), pytest.raises(ValueError):
        ns['discover'](fetch_page)
    ns['crawl_kind'].assert_not_called()
    fetch_page.assert_not_called()
