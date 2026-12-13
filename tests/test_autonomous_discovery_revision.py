"""Regression tests for provider intent, persistent discovery and billing isolation."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sales_manager.research.access import verify_free_access
from sales_manager.research.providers import ExaProvider, GDELTProvider, MediaWikiProvider, SearchResult
from sales_manager.research.service import ResearchService, MARKET_INDEX_LIMIT
from sales_manager.storage import Store, now


def test_statistics_directory_failover_preserves_retry_and_checks_publisher(tmp_path):
    from sales_manager.research.providers import RSSProvider
    from sales_manager.research.safe_http import FetchError, TransientFetchError

    country = 'Армения'
    first, second = RSSProvider.STATISTICS_DIRECTORIES
    store = Store(tmp_path / 'offices.sqlite3')
    try:
        service = ResearchService(store, SimpleNamespace(get=lambda _: ''))
        task = service._market_feed_task(first, 'statistics_directory', country, [country])
        run = store.execute('INSERT INTO job_runs(kind,status,created_at,updated_at) VALUES(?,?,?,?)',
                            ('market', 'running', now(), now()))
        provider = Mock()
        timeout = TransientFetchError('upstream timeout', 12)
        provider.fetch.side_effect = [timeout, {'url': second, 'text': '<html></html>'}]
        with pytest.raises(TransientFetchError) as failure:
            service._market_input(run, provider, task, lambda _: None)
        assert failure.value.retry_after == 12

        provider.fetch.side_effect = [
            {'url': 'https://other.example/catalog', 'text': '<table><tr><td>ARM</td><td>Armenia</td>'
                '<td><a href="https://unverified.am/">Agency</a></td></tr></table>'},
            {'url': second, 'text': '<html></html>'}]
        with pytest.raises(FetchError) as failure:
            service._market_input(run, provider, task, lambda _: None)
        assert not isinstance(failure.value, TransientFetchError)
        assert not store.query('SELECT id FROM job_queue')
    finally:
        store.close()


def test_gdelt_company_and_market_queries_are_distinct():
    request = Mock(return_value={'articles': []})
    provider = GDELTProvider(request)
    for name in ('мука', 'сахар', 'мотоциклы', 'аэрогриль', 'смартфон'):
        assert provider.product_topic(name), name
        provider.search(name, 'Россия')
        market = request.call_args.kwargs['params']['query']
        provider.buyer_search(name, 'Россия')
        buyer = request.call_args.kwargs['params']['query']
        assert 'demand OR sales' in market
        assert 'manufacturers OR distributors' in buyer
        assert market != buyer
        assert provider.product_topic(name) in market and provider.product_topic(name) in buyer


def test_publisher_index_preserves_all_entries_and_prioritizes_diversity(tmp_path):
    store = Store(tmp_path / 'jobs.sqlite3')
    try:
        service = ResearchService(store, SimpleNamespace(get=lambda _: ''))
        entries = [SearchResult(f'https://example.org/{i}', metadata={'screened_kinds': ['coffee']})
                   for i in range(MARKET_INDEX_LIMIT + 10)]
        entries[-1].metadata['screened_kinds'] = ['tea']
        ordered = service._sample_market_index(entries)
        assert len(ordered) == len(entries)
        assert ordered[:2] == [entries[0], entries[-1]]
        assert {entry.url for entry in ordered} == {entry.url for entry in entries}
    finally:
        store.close()


def test_feed_discovery_requires_fetched_origin_and_is_nonrecursive(tmp_path):
    store = Store(tmp_path / 'jobs.sqlite3')
    try:
        service = ResearchService(store, SimpleNamespace(get=lambda _: ''))
        run = store.execute('INSERT INTO job_runs(kind,status,created_at,updated_at) VALUES(?,?,?,?)',
                            ('market', 'running', now(), now()))
        metadata = {'selected_countries': ['Россия'], 'advertised_feeds': [
            'https://publisher.example/rss', 'https://publisher.example/duplicate',
            'https://other.example/rss', 'http://publisher.example/rss']}
        service._discover_published_feeds(run, metadata)
        assert not store.query('SELECT payload FROM job_queue')
        metadata['feed_discovery_origin'] = 'https://publisher.example/article'
        service._discover_published_feeds(run, metadata)
        service._discover_published_feeds(run, metadata)
        service._discover_published_feeds(run, {'selected_countries': ['Россия'],
            'feed_discovery_origin': 'https://other.example/article',
            'advertised_feeds': ['https://other.example/rss'], 'discovered_feed': True})
        (row,) = store.query('SELECT payload FROM job_queue')
        assert json.loads(row['payload'])['query'] == 'https://publisher.example/rss'
    finally:
        store.close()


def test_tavily_proof_cannot_enable_another_provider(tmp_path):
    store = Store(tmp_path / 'jobs.sqlite3')
    try:
        service = ResearchService(store, SimpleNamespace(get=lambda _: 'key'))
        proof = verify_free_access('tavily', 'key', Mock(return_value={
            'account': {'current_plan': 'Researcher', 'plan_limit': 1000,
                        'plan_usage': 0, 'paygo_limit': 0, 'paygo_usage': 0},
            'key': {'limit': 100, 'usage': 0}}))
        store.set_setting('search.tavily_free_access', proof)
        store.set_setting('search.exa_free_access', proof)
        assert service._free_allowed('tavily', 'key')
        assert not service._free_allowed('exa', 'key')
        assert not service._verify_access('exa', 'key')['allowed']
    finally:
        store.close()


def test_service_dispatches_company_query_and_keeps_market_cache_separate(tmp_path):
    store = Store(tmp_path / 'jobs.sqlite3')
    try:
        service = ResearchService(store, SimpleNamespace(get=lambda _: ''))
        request = Mock(return_value={'articles': [{'url': 'https://example.org/article'}]})
        provider = GDELTProvider(request)
        service._search('gdelt', provider, 'мука', 'Россия')
        service._company_scope = 'test-company-scope'
        service._search('gdelt', provider, 'мука', 'Россия')
        assert request.call_count == 2
        assert 'manufacturers' in request.call_args.kwargs['params']['query']
        service._search('gdelt', provider, 'мука', 'Россия')
        assert request.call_count == 2
    finally:
        store.close()


def test_trade_scope_covers_all_supported_markets_and_deduplicates(tmp_path):
    from sales_manager.research.geography import canonical_countries
    countries = canonical_countries(['RU', 'BY', 'KZ', 'AM', 'AZ', 'KG', 'MD', 'TJ', 'TM', 'UZ', 'DE', 'NL', 'FR'])
    assert len(countries) == 10
    store = Store(tmp_path / 'scopes.sqlite3')
    try:
        service = ResearchService(store, SimpleNamespace(get=lambda _: ''))
        run = store.execute('INSERT INTO job_runs(kind,status,created_at,updated_at) VALUES(?,?,?,?)',
                            ('market', 'running', now(), now()))
        tasks = list(service._trade_tasks('кофе', countries))
        assert [len(task['search_scope']) for task in tasks] == [10]
        assert [country for task in tasks for country in task['search_scope']] == countries
        for task in tasks:
            service._enqueue(run, task)
            service._enqueue(run, dict(task, search_scope=task['search_scope'][::-1]))
        queued = store.query('SELECT payload FROM job_queue WHERE run_id=?', (run,))
        assert len(queued) == 1
        assert all(json.loads(row['payload'])['selected_countries'] == countries for row in queued)
        # Different subsets of the same selected markets must not collide.
        for scope in (countries[:2], countries[2:4]):
            service._enqueue(run, {'phase': 'search', 'provider': 'gdelt', 'query': 'кофе',
                'country': '', 'market': True, 'search_scope': scope, 'selected_countries': countries})
        assert len(store.query('SELECT payload FROM job_queue WHERE run_id=?', (run,))) == 3
    finally:
        store.close()


def test_wikidata_localized_label_is_a_hint_and_ambiguity_fails_closed():
    from sales_manager.research.providers import WikidataProvider
    def entity(qid, russian, english, german):
        return {'id': qid, 'labels': {lang: {'language': lang, 'value': value}
            for lang, value in [('ru', russian), ('en', english), ('de', german)]}, 'aliases': {}}
    one = entity('Q123', 'подшипник', 'bearing', 'Lager')
    two = entity('Q456', 'подшипник', 'bearing', 'Wälzlager')
    request = Mock(side_effect=[{'search': [{'id': 'Q123'}]}, {'entities': {'Q123': one}}])
    labels = WikidataProvider(request).product_labels('подшипник', ['de', 'en'])
    assert labels == {'de': {'name': 'Lager', 'source': 'https://www.wikidata.org/wiki/Q123'},
                      'en': {'name': 'bearing', 'source': 'https://www.wikidata.org/wiki/Q123'}}
    assert request.call_count == 2
    request = Mock(side_effect=[{'search': [{'id': 'Q123'}, {'id': 'Q456'}]},
                                {'entities': {'Q123': one, 'Q456': two}}])
    assert WikidataProvider(request).product_labels('подшипник', ['de']) == {}
    request = Mock(return_value={'search': [{'id': 'Q123'}], 'search-continue': 20})
    assert WikidataProvider(request).product_labels('подшипник', ['de']) == {}
    request.assert_called_once()


def test_company_plan_uses_local_terms_without_replacing_original_product(tmp_path):
    from sales_manager.research.geography import canonical_countries
    store = Store(tmp_path / 'buyer-language.sqlite3')
    try:
        service = ResearchService(store, SimpleNamespace(get=lambda _: ''))
        countries = canonical_countries(['KZ'])
        mediawiki = MediaWikiProvider(Mock(return_value={}))
        entity_tasks = service._company_tasks('мука', countries, {'mediawiki': mediawiki})
        assert {task['query'] for task in entity_tasks if task.get('provider') == 'mediawiki'} == {'мука', 'ұн'}

        request = Mock(return_value={'result': {'content': []}})
        exa = ExaProvider('', request)
        tasks = service._company_tasks('мука', countries, {'mediawiki': mediawiki, 'exa': exa})
        regional, = [task for task in tasks if task.get('provider') == 'exa' and 'көтерме сауда' in task['query']]
        assert regional['query'] == 'ұн көтерме сауда Қазақстан'
        service._search('exa', exa, regional['query'], regional['country'])
        request.assert_called_once()
        assert request.call_args.kwargs['json']['params']['arguments']['query'] == regional['query']
    finally:
        store.close()
