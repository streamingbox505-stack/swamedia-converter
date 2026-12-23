"""Exom age metadata is not a conversion eligibility gate."""
import pytest
from swamedia import policy
from swamedia.cli import auto_approvals
from swamedia.collector import catalog_records


@pytest.mark.parametrize('series', [False, True])
@pytest.mark.parametrize('rating', ['18+', '21+', 'PG', 'PG-13', 'R', '', None])
def test_exom_age_rating_does_not_block_movie_or_series(series, rating):
    records, _, _ = catalog_records([{'id': '1', 'title': 'Example',
                                     'is_series': series, 'is_published': True,
                                     'age_rating': rating}])
    assert policy.classify(records['exom-1']).status == 'source_regular'
    approvals, skipped = auto_approvals(records, [])
    assert skipped == 0
    assert policy.approved_ids(records, approvals) == ({'exom-1'}, [])


def test_exom_conflicting_age_ratings_do_not_block():
    rec = {'type': 'movie', 'source_provider': 'exom_catalog',
           'age_rating': '18+', 'age_ratings': ['PG', '16+']}
    assert policy.classify(rec).status == 'source_regular'


@pytest.mark.parametrize('metadata', [{'is_adult': True}, {'genre': ['Adult']},
                                     {'title': 'XXX'}, {'video_url': 'https://example.com/adult/movie.mp4'}])
def test_exom_other_content_checks_are_unchanged(metadata):
    rec = {'type': 'movie', 'source_provider': 'exom_catalog', 'age_rating': '18+', **metadata}
    assert policy.classify(rec).status == 'excluded'


@pytest.mark.parametrize('rating,status', [('18+', 'excluded'), ('', 'needs_review'),
                                         ('PG-13', 'needs_review'), ('16+', 'source_regular')])
def test_other_sources_keep_age_policy(rating, status):
    assert policy.classify({'type': 'movie', 'id': 'exom-lookalike',
                            'age_rating': rating}).status == status
