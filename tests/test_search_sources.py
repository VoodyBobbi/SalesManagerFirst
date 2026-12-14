import json
import time
from unittest.mock import Mock, patch

import httpx
import pytest

from sales_manager.research.providers import (EXA_PUBLIC_SEARCH, KEYED_PROVIDERS, KEYLESS_PROVIDERS, ExaProvider, GDELTProvider, OverpassProvider, WikidataProvider,
    TavilyProvider, SerperProvider, JinaProvider, MediaWikiProvider, RSSProvider, SearchResult,
    ProviderError, NoSourcesError, QuotaError, RateLimitError, InvalidKeyError, MissingKeyError,
    InvalidResponseError, FirecrawlProvider, check_response, json_http)
from sales_manager.research.extraction import parse_feed, sitemap_links
from sales_manager.research.safe_http import FetchError, FetchResult, SafeFetcher
from sales_manager.research.service import ResearchService
from sales_manager.storage.store import Store


def test_exa_anonymous_search_parses_sse_without_using_an_api_key(monkeypatch):
    from sales_manager.research import providers
    body = {'jsonrpc': '2.0', 'id': 1, 'result': {'content': [{'type': 'text', 'text':
        'Title: A report\nURL: https://news.example/first\nPublished: 2026-11-18T00:00:00Z\n'
        'Author: N/A\nHighlights:\nMeasurements\n\n---\n\nTitle: Another report\n'
        'URL: https://news.example/second\nPublished: N/A\nAuthor: N/A\nHighlights:\nSource excerpt'}]}}

    def handle(request):
        assert str(request.url) == EXA_PUBLIC_SEARCH and request.method == 'POST'
        assert not request.headers.get('authorization') and not request.headers.get('x-api-key')
        params = json.loads(request.content)['params']
        assert params == {'name': 'web_search_exa', 'arguments': {'query': 'coffee Germany', 'numResults': 2}}
        return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                              content=': heartbeat\n\nevent: message\ndata: ' + json.dumps(body) + '\n\n')

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(providers, '_provider_client', lambda **_: client)
        results = ExaProvider('').search('coffee Germany', 'Germany', limit=2)
    assert [(result.url, result.snippet, result.published_at) for result in results] == [
        ('https://news.example/first', 'Measurements', '2026-11-18T00:00:00Z'),
        ('https://news.example/second', 'Source excerpt', ''),
    ]


def test_exa_anonymous_advanced_search_reads_nested_results_and_excludes_publishers(monkeypatch):
    from sales_manager.research import providers

    def handle(request):
        assert request.url.params['tools'] == 'web_search_advanced_exa'
        assert request.url.host == 'mcp.exa.ai'
        assert not request.headers.get('authorization') and not request.headers.get('x-api-key')
        params = json.loads(request.content)['params']
        assert params == {'name': 'web_search_advanced_exa', 'arguments': {
            'query': 'market report', 'numResults': 2, 'type': 'lite', 'excludeDomains': ['original.example']}}
        items = [{'url': 'https://other.example/report', 'highlights': ['Sales increased.'],
                  'title': 'Quarterly report', 'publishedDate': '2026-03-20'}, {'url': None},
                 {'url': 'https://other.example/report'}, {'url': 'https://third.example/report', 'text': 'New survey'}]
        content = [{'type': 'text', 'text': json.dumps({'requestId': 'example', 'results': items})}]
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': 1, 'result': {'content': content}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(providers, '_provider_client', lambda **_: client)
        results = ExaProvider('').search('market report', 'Молдова', limit=2, exclude_domains=['original.example'])
    assert [(r.url, r.snippet, r.published_at) for r in results] == [
        ('https://other.example/report', 'Sales increased.', '2026-03-20'),
        ('https://third.example/report', 'New survey', '')]


def test_overpass_falls_back_once_and_respects_primary_cooldown(monkeypatch):
    from sales_manager.research import providers

    requests = []

    def handle(request):
        requests.append(request.url.host)
        assert request.url.params['data'].startswith('[out:json]')
        if request.url.host == 'maps.vk.com':
            return httpx.Response(504, text='Gateway Timeout', headers={'Retry-After': '60'})
        assert request.url.host == 'overpass.private.coffee'
        return httpx.Response(200, json={'elements': [
            {'type': 'node', 'id': 42, 'tags': {'name': 'Магазин', 'shop': 'coffee',
                                                'website': 'https://coffee.example'}}]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(providers, '_provider_client', lambda **_: client)
        source = OverpassProvider(use_get=True)
        for _ in range(2):
            candidate, = source.probe()
            assert candidate.url == 'https://coffee.example'
            assert candidate.metadata['source_url'] == 'https://www.openstreetmap.org/node/42'
    assert requests == ['maps.vk.com', 'overpass.private.coffee', 'overpass.private.coffee']


@pytest.fixture
def service(tmp_path):
    store = Store(tmp_path / 'sources.sqlite3')
    keys = {}
    result = ResearchService(store, Mock(get=lambda name, default='': keys.get(name, default)))
    result.test_keys = keys
    yield result
    store.close()


def test_parallel_provider_credits_follow_the_request_row(service):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    first_started, second_finished = Event(), Event()

    def request(method, url, **kwargs):
        if url.endswith('/first'):
            first_started.set()
            assert second_finished.wait(5)
            return {'costDollars': {'total': 1}}
        return {'costDollars': {'total': 2}}

    def invoke(path):
        try:
            return service._json('GET', 'https://api.exa.ai/' + path)
        finally:
            if path == 'second':
                second_finished.set()
            service.store.close()

    with patch('sales_manager.research.service.json_http', side_effect=request), ThreadPoolExecutor(2) as pool:
        first = pool.submit(invoke, 'first')
        assert first_started.wait(5)
        second = pool.submit(invoke, 'second')
        second.result(timeout=5)
        first.result(timeout=5)

    assert service.store.query('SELECT credits FROM usage_log ORDER BY id') == [{'credits': 1}, {'credits': 2}]


def test_keyless_default_is_real_adapters_no_ai(service):
    sources = service._providers()
    assert set(KEYLESS_PROVIDERS) <= set(sources)
    assert not {'tavily', 'serper', 'jina'} & set(sources)
    assert isinstance(sources['exa'], ExaProvider) and not sources['exa'].key
    assert service.search_mode() == 'Режим поиска: базовый — без API-ключей'
    product = service.store.ensure_product('кофе')
    available = {'overpass': Mock(search=Mock(return_value=[SearchResult(
        'https://www.openstreetmap.org/node/15', 'Кафе', 'amenity=cafe', 'Россия',
        metadata={'provider': 'overpass', 'source_url': 'https://www.openstreetmap.org/node/15',
                  'segment_verified': True, 'tags': {'amenity': 'cafe'}, 'phones': ['+79991234567']})]))}
    with patch.object(service, '_providers', return_value=available):
        result = service.find_companies(product['id'], ['Россия'])
    assert result['count'] == 1 and result['status'] == 'complete'
    assert service.store.query("SELECT * FROM usage_log WHERE provider='gigachat'") == []


def test_checkbox_cannot_prove_tavily_billing_is_disabled(service):
    service.test_keys['tavily_key'] = 'trial-key'
    service.store.set_setting('search.tavily_enabled', True)
    assert 'tavily' not in service._providers()
    service.store.set_setting('search.free_confirmed', True)
    assert 'tavily' not in service._providers()
    assert service.search_mode() == 'Режим поиска: базовый — без API-ключей'
    assert 'бесплатный' in service.provider_status('tavily')['message']
    with patch.object(service, '_access_request', return_value={}), patch.object(service, '_json') as request:
        with pytest.raises(ProviderError, match='тарифе'):
            service.test_provider('tavily')
        request.assert_not_called()


def test_recent_tavily_billing_proof_is_reused_for_new_search(service):
    from sales_manager.research.access import verify_free_access
    service.test_keys['tavily_key'] = 'trial-key'
    service.store.set_setting('search.tavily_enabled', True)
    proof = verify_free_access('tavily', 'trial-key', lambda *args, **kwargs: {
        'account': {'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 20,
                    'paygo_limit': 0, 'paygo_usage': 0},
        'key': {'limit': 500, 'usage': 10}})
    service.store.set_setting('search.tavily_free_access', proof)
    provider = TavilyProvider('trial-key', request=Mock(return_value={'results': []}))
    with patch.object(service, '_access_request') as usage_request:
        assert service._search('tavily', provider, 'unique cache-miss query', 'Россия') == []
    usage_request.assert_not_called()


def test_rss_connection_check_can_read_all_eleven_feeds(service):
    html = '<rss><channel><item><title>Новости рынка кофе</title><link>https://feed.example/story</link></item></channel></rss>'
    service.fetcher.fetch_document = Mock(side_effect=lambda url: FetchResult(
        url, 200, (html if url == RSSProvider.DEFAULT_URLS[-1] else '<rss><channel/></rss>').encode('utf-8'),
        'application/rss+xml'))
    provider = RSSProvider(service._document)
    with patch.object(service, '_providers', return_value={'rss': provider}):
        result = service.test_provider('rss')
    assert 'Соединение проверено' in result
    assert service.fetcher.fetch_document.call_count == len(RSSProvider.DEFAULT_URLS) == 11


def test_billing_guard_skips_old_route_and_continues_other_tasks(service):
    service.test_keys['tavily_key'] = 'trial-key'
    service.store.set_setting('search.tavily_enabled', True)
    service.store.set_setting('search.free_confirmed', True)
    tavily = {'phase': 'search', 'provider': 'web', 'query': 'кофе', 'country': 'Россия', 'route': ['tavily']}
    open_task = {'phase': 'search', 'provider': 'gdelt', 'query': 'кофе', 'country': 'Россия'}
    open_source = Mock(search=Mock(return_value=[]))
    result = service._run('companies', None, ['Россия'], [tavily, open_task],
                          {'gdelt': open_source}, lambda _: None, None)
    assert result['status'] == 'complete'
    assert result['billing_blocked_sources'] == ['tavily']
    assert open_source.search.call_count == 1
    skipped = service.store.one("SELECT * FROM job_queue WHERE error LIKE 'Пропущено:%'")
    assert skipped and skipped['status'] == 'done'


def test_saved_queue_continues_after_billing_guard_blocks_source(service):
    task = {'phase': 'search', 'provider': 'web', 'query': 'кофе', 'country': 'Россия', 'route': ['tavily']}
    from sales_manager.research.service import Paused
    first = Mock(search=Mock(side_effect=Paused('Закрытие приложения')))
    saved = service._run('companies', None, ['Россия'], [task], {'tavily': first}, lambda _: None, None)
    assert saved['status'] == 'interrupted'
    service.test_keys['tavily_key'] = 'trial-key'
    service.store.set_setting('search.tavily_enabled', True)
    open_task = {'phase': 'search', 'provider': 'gdelt', 'query': 'кофе', 'country': 'Россия'}
    open_source = Mock(search=Mock(return_value=[]))
    resumed = service._run('companies', None, ['Россия'], [open_task], {'gdelt': open_source}, lambda _: None, None)
    assert resumed['run_id'] == saved['run_id'] and resumed['status'] == 'complete'
    assert open_source.search.call_count == 1
    assert service.store.one("SELECT status FROM job_queue WHERE error LIKE 'Пропущено:%'")['status'] == 'done'


def test_unexpected_company_failure_does_not_stop_remaining_queue(service):
    calls = []
    def process_company(product_id, result, manual, emit, **kwargs):
        calls.append(result.url)
        if len(calls) == 1:
            raise RuntimeError('unexpected company parser failure')
    tasks = [
        {'phase': 'company', 'result': SearchResult('https://first.example/').to_dict(), 'manual': False},
        {'phase': 'company', 'result': SearchResult('https://second.example/').to_dict(), 'manual': False},
    ]
    service._company = process_company

    result = service._run('companies', None, ['Россия'], tasks,
                          {}, lambda _: None, None)

    assert result['status'] == 'complete'
    assert calls == ['https://first.example/', 'https://second.example/']
    rows = service.store.query('SELECT status,error FROM job_queue ORDER BY id')
    assert rows[0]['status'] == 'done' and rows[0]['error'].startswith('RuntimeError:')
    assert rows[1]['status'] == 'done' and rows[1]['error'] == ''


def test_sqlite_failure_still_fails_research_run(service):
    import sqlite3

    provider = Mock(search=Mock(side_effect=sqlite3.OperationalError('database is locked')))
    task = {'phase': 'search', 'provider': 'gdelt', 'query': 'кофе', 'country': 'Россия'}

    with pytest.raises(sqlite3.OperationalError):
        service._run('companies', None, ['Россия'], [task], {'gdelt': provider}, lambda _: None, None)

    assert service.store.one('SELECT status,reason FROM job_runs')['status'] == 'failed'


@pytest.mark.parametrize('name', ['tavily', 'serper', 'exa', 'jina', 'firecrawl'])
def test_keyed_sources_never_search_when_billing_unknown(service, name):
    service.test_keys[name + '_key'] = 'test-key'
    service.store.set_setting('search.' + name + '_enabled', True)
    service.store.set_setting('search.free_confirmed', True)
    providers = service._providers()
    if name == 'exa':
        assert providers[name].key == ''
        assert name in service.available_sources('companies')
    else:
        assert name not in providers
    assert name in service.billing_blocked_sources()


def test_firecrawl_requires_commercial_authorization(service):
    from threading import Event

    service._json = Mock()
    assert 'firecrawl' not in service._providers()
    assert service.provider_status('firecrawl')['status'] == 'Коммерческий доступ не подтверждён'
    assert service.test_provider('firecrawl', cancel=Event())['failed']
    service._json.assert_not_called()


def test_exa_check_uses_public_search_with_saved_key_and_observes_cooldown(service):
    from threading import Event
    from sales_manager.research.providers import EXA_PUBLIC_SEARCH

    service.test_keys['exa_key'] = 'unmetered-mode-not-proven'
    service._json = Mock(return_value={'result': {'content': [
        {'type': 'text', 'text': 'Title: Coffee data\nURL: https://trade.example/report\nHighlights: Retail prices'},
    ]}})
    checked = service.test_provider('exa', cancel=Event())
    assert not checked.get('failed')
    assert checked['settings']['search.exa_free_access']['allowed'] is False
    service._json.assert_called_once()
    assert service._json.call_args.args[1] == EXA_PUBLIC_SEARCH
    assert 'unmetered-mode-not-proven' not in str(service._json.call_args)
    for key, value in checked['settings'].items():
        service.store.set_setting(key, value)
    status = service.provider_status('exa')
    assert status['status'] == 'Работает'
    assert 'веб-поиска без ключа' in status['access_note']
    assert 'служебный ключ' in status['access_note']

    service._record_status('exa', RateLimitError('Public quota cooldown', retry_after=300), search_key='')
    delayed = service.test_provider('exa', cancel=Event())
    assert delayed['failed'] and delayed['message'] == 'Public quota cooldown'
    service._json.assert_called_once()
    assert 'search.exa_anonymous_status' not in delayed['settings']


def test_tavily_basic_has_no_answer_raw_content_or_auto_upgrade():
    request = Mock(return_value={'results': [{'url': 'https://real.example/', 'content': 'Факт'}]})
    result = TavilyProvider('key', request).search('кофе Россия', 'Россия', 100)
    assert result[0].metadata['provider'] == 'tavily'
    body = request.call_args.kwargs['json']
    assert body['search_depth'] == 'basic' and body['auto_parameters'] is False
    assert body['include_answer'] is False and body['include_raw_content'] is False
    assert body['max_results'] == 10 and 'api_key' not in body


def test_serper_and_jina_use_documented_headers_and_compact_output():
    request = Mock(return_value={'organic': [{'link': 'https://real.example/', 'snippet': 'Факт'}]})
    assert SerperProvider('key', request).search('кофе', 'Казахстан')[0].url == 'https://real.example/'
    assert request.call_args.args[1] == 'https://google.serper.dev/search'
    assert request.call_args.kwargs['json']['gl'] == 'kz'
    request.return_value = {'data': [{'url': 'https://real.example/', 'description': 'Факт'}]}
    assert JinaProvider('key', request).search('кофе', 'Россия')
    assert request.call_args.kwargs['headers']['X-Respond-With'] == 'no-content'
    with pytest.raises(MissingKeyError):
        JinaProvider('', request).search('кофе', 'Россия')


@pytest.mark.parametrize('code,body,expected', [(401, {}, InvalidKeyError),
    (432, {}, QuotaError), (433, {}, QuotaError), (402, {}, QuotaError),
    (429, {'error': 'Insufficient credits'}, QuotaError), (429, {}, RateLimitError),
    (503, {}, ProviderError), (200, {'error': {'code': 'maxlag'}}, RateLimitError)])
def test_error_states(code, body, expected):
    with pytest.raises(expected):
        check_response(code, body, {'Retry-After': '120'})


def test_rate_limit_not_quota_and_retry_after_respected(service):
    with pytest.raises(RateLimitError) as error:
        check_response(429, {}, {'retry-after': '180'})
    assert error.value.status == 'Временное ограничение'
    provider = Mock(search=Mock(side_effect=error.value))
    with pytest.raises(RateLimitError):
        service._search('gdelt', provider, 'кофе', 'Россия')
    state = service.provider_status('gdelt')
    assert state['retry_until'] >= time.time() + 179
    with pytest.raises(ProviderError):
        service._search('gdelt', provider, 'кофе', 'Россия')
    assert provider.search.call_count == 1
    assert 'gdelt' not in service.available_sources()


def test_saved_gdelt_pause_is_visible_in_status_and_manual_check(service):
    service.store.set_setting('search.gdelt_pause', {
        'retry_until': time.time() + 4800, 'failures': 1, 'rate_limited': True})
    state = service.provider_status('gdelt')
    assert state['status'] == RateLimitError.status
    assert state['retry_until'] > time.time() + 4700
    assert 'ограничил' in state['message']
    result = service.test_provider('gdelt', cancel=__import__('threading').Event())
    assert result['failed'] is True
    assert 'ограничение' in result['message'].casefold() or 'отложен' in result['message'].casefold()
    saved = result['settings']['search.gdelt_status']
    assert saved['status'] == RateLimitError.status
    assert saved['retry_until'] > time.time() + 4700
    assert 'следующая проверка' not in state  # the time is formatted by the interface


def test_expired_gdelt_pause_is_not_reported_as_a_cooldown(service):
    service.store.set_setting('search.gdelt_pause', {
        'retry_until': time.time() - 1, 'failures': 1, 'rate_limited': True})
    state = service.provider_status('gdelt')
    assert state.get('retry_until', 0) == 0
    assert state['status'] == 'Не проверен'


def test_gdelt_compacts_full_geography_without_extra_requests():
    from sales_manager.research.geography import COUNTRY_ENGLISH

    request = Mock(return_value={})
    assert GDELTProvider(request).search('электроника', '', countries=list(COUNTRY_ENGLISH)) == []
    request.assert_called_once()
    query = request.call_args.kwargs['params']['query']
    assert len(query) <= 220
    assert all(region in query for region in COUNTRY_ENGLISH.values())


def test_gdelt_pause_avoids_dispatch_across_services_until_recovery(service, monkeypatch):
    from sales_manager.research import service as research_module
    from sales_manager.research.providers import GDELT_URL

    http = Mock(side_effect=[RateLimitError('HTTP 429', retry_after=400), {'articles': []}])
    monkeypatch.setattr(research_module, 'json_http', http)
    monkeypatch.setattr(research_module, '_GDELT_REQUEST_CLOCK', {})

    with pytest.raises(RateLimitError):
        service._json('GET', GDELT_URL, params={'query': 'coffee'})
    pause = service.store.get_setting('search.gdelt_pause')
    assert pause['retry_until'] >= time.time() + 399

    resumed = ResearchService(service.store, service.secrets)
    with pytest.raises(RateLimitError):
        resumed._json('GET', GDELT_URL, params={'query': 'sugar'})
    http.assert_called_once()
    assert service.store.one("SELECT count(*) AS n FROM usage_log WHERE provider='gdelt'")['n'] == 1

    service.store.set_setting('search.gdelt_pause', {**pause, 'retry_until': time.time() - 1})
    research_module._GDELT_REQUEST_CLOCK.clear()
    assert resumed._json('GET', GDELT_URL, params={'query': 'sugar'}) == {'articles': []}
    assert service.store.get_setting('search.gdelt_pause') == {}
    assert http.call_count == 2


@pytest.mark.parametrize('failure', [QuotaError('Бесплатный лимит исчерпан'), ProviderError('Недоступен')])
def test_web_quota_or_unavailable_falls_back_once(service, failure):
    service.store.set_setting('search.tavily_enabled', True)
    first = Mock(search=Mock(side_effect=failure))
    second = Mock(search=Mock(return_value=[SearchResult('https://real.example/')]))
    task = {'phase': 'search', 'provider': 'web', 'query': 'кофе', 'country': 'Россия',
            'route': ['tavily', 'serper'], 'next_provider': 0}
    messages = []
    with patch.object(service, '_enqueue') as enqueue:
        service._handle(1, 1, task, {'tavily': first, 'serper': second}, messages.append)
    assert second.search.call_count == 1 and enqueue.call_count == 1
    assert any(str(failure) in m for m in messages)
    assert service.provider_status('tavily')['status'] in ('Нет ключа', failure.status)


def test_no_sources_does_not_create_empty_job(service):
    for name in list(KEYED_PROVIDERS) + list(KEYLESS_PROVIDERS):
        service.store.set_setting('search.' + name + '_enabled', False)
    with pytest.raises(NoSourcesError, match='Нет доступных источников'):
        service.research_market(['Россия'])
    product = service.store.ensure_product('кофе')
    with pytest.raises(NoSourcesError):
        service.find_companies(product['id'], ['Россия'])
    assert service.store.query('SELECT * FROM job_runs') == []
    with patch.object(service, '_page', side_effect=FetchError('Недоступен')):
        result = service.find_companies(product['id'], ['Россия'], manual_url='https://real.example/')
    assert result['status'] == 'complete'
    assert service.store.one('SELECT * FROM company_fit')['manual'] == 1


def test_unavailable_sources_finish_and_new_provider_can_start_new_search(service):
    first = Mock(search=Mock(side_effect=QuotaError('Лимит исчерпан')))
    task = {'phase': 'search', 'provider': 'web', 'query': 'кофе', 'country': 'Россия', 'route': ['tavily']}
    result = service._run('companies', None, ['Россия'], [task], {'tavily': first}, lambda _: None, None)
    assert result['status'] == 'complete' and result['reason'] == 'sources_unavailable'
    assert service.store.one('SELECT * FROM job_queue')['status'] == 'done'
    second = Mock(search=Mock(return_value=[]))
    result2 = service._run('companies', None, ['Россия'], [task], {'serper': second}, lambda _: None, None)
    assert result2['run_id'] != result['run_id'] and result2['status'] == 'complete'
    assert second.search.called


def test_empty_is_success_not_quota_and_bad_schema_is_not_success(service):
    request = Mock(return_value={'results': []})
    provider = TavilyProvider('key', request)
    assert provider.search('кофе', 'Россия') == []
    request.return_value = {'unexpected': []}
    with pytest.raises(InvalidResponseError):
        provider.search('кофе', 'Россия')


def test_firecrawl_auth_required_never_counts_as_success():
    transport = httpx.MockTransport(lambda request: httpx.Response(401, json={'error': 'Unauthorized'}))
    with httpx.Client(transport=transport) as client, patch('sales_manager.research.providers._provider_client', return_value=client):
        with pytest.raises(MissingKeyError):
            FirecrawlProvider().search('кофе', 'Россия')


def test_provider_client_is_pooled_and_closed(monkeypatch):
    from sales_manager.research import providers

    factory = Mock()
    monkeypatch.setattr(providers, '_http_client', None)
    monkeypatch.setattr(providers.httpx, 'Client', factory)
    assert providers._provider_client() is providers._provider_client()
    assert factory.call_count == 1
    providers.close_provider_http()
    factory.return_value.close.assert_called_once()


def test_mediawiki_references_not_claimed_official():
    request = Mock(return_value={'query': {'pages': {'1': {'title': 'Факт',
        'fullurl': 'https://ru.wikipedia.org/wiki/Test', 'extract': 'Описание',
        'extlinks': [{'*': 'https://reference.example/'}]}}}})
    result = MediaWikiProvider(request).search('кофе', 'Россия')[0]
    assert result.metadata['discovery_urls'] == ['https://reference.example/']
    assert 'website' not in result.metadata
    assert request.call_args.kwargs['params']['exchars'] == 1200


@pytest.mark.parametrize('url,status,body,reason,retry_after', [
    ('https://api.gdeltproject.org/api/v2/doc/doc', 429, 'rate limit', 'gdelt_rate_limit', 180),
    ('https://api.gdeltproject.org/api/v2/doc/doc', 200, 'Please limit requests to one every 5 seconds',
     'gdelt_rate_limit', 180),
    ('https://overpass.private.coffee/api/interpreter', 200, '<p>runtime error: Unix_Socket::7</p>',
     'overpass_backend_unavailable', 180),
    ('https://ru.wikipedia.org/w/api.php', 403, 'Scripts should use an informative User-Agent',
     'user_agent_rejected', 180),
])
def test_provider_diagnostics_keep_wire_status_and_safe_reason(monkeypatch, url, status, body, reason, retry_after):
    from sales_manager.core import diagnostics
    from sales_manager.research import providers

    def handle(request):
        if request.url.host == 'ru.wikipedia.org':
            assert request.headers['User-Agent'] == providers.WIKIMEDIA_USER_AGENT
            assert 'https://github.com/VoodyBobbi/SalesManagerFirst/issues' in request.headers['User-Agent']
        return httpx.Response(status, text=body + ' secret-response-value', headers={'Retry-After': '180'})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(providers, '_provider_client', lambda **_: client)
        with pytest.raises(ProviderError) as error:
            json_http('GET', url)
    assert error.value.http_status == status
    # Even on an application-level refusal the server's explicit delay
    # takes precedence over our shorter transient-error backoff.
    assert error.value.retry_after == retry_after
    with patch.object(diagnostics.logger, 'info') as write:
        diagnostics.log_transport(httpx.URL(url).host, 'GET', time.monotonic(), error=error.value)
    payload = json.loads(write.call_args.args[1])
    assert payload['http_status'] == status
    assert payload['reason'] == reason
    assert 'secret-response-value' not in write.call_args.args[1]


def test_rss_atom_parsing_and_cache_safe_content():
    xml = '''<rss><channel><item><title>Спрос на кофе вырос на 10%</title>
       <link>https://report.example/coffee</link><description>Рост продаж кофе</description>
       <pubDate>2026-11-10</pubDate></item></channel></rss>'''
    result = RSSProvider(Mock(return_value={'url': 'https://feed.example/', 'text': xml}),
                         ['https://feed.example/']).search('кофе', 'Россия')
    assert result[0].metadata['feed_url'] == 'https://feed.example/'
    assert RSSProvider(Mock(return_value={'url': 'https://feed.example/', 'text': xml}),
                       ['https://feed.example/']).search('ноутбук', 'Россия') == []
    atom = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Товар</title><link href="https://real.example/"/></entry></feed>'
    assert parse_feed(atom, 'https://feed.example/')[0].url == 'https://real.example/'
    with pytest.raises(InvalidResponseError):
        parse_feed('<!DOCTYPE x [<!ENTITY e SYSTEM "file:///private">]><rss/>', 'https://feed.example/')


def test_sitemap_only_same_site_useful_links_no_entities():
    xml = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://real.example/contact</loc></url><url><loc>http://localhost/contact</loc></url></urlset>'
    assert sitemap_links(xml, 'https://real.example/') == ['https://real.example/contact']
    assert sitemap_links('<!DOCTYPE x><urlset/>', 'https://real.example/') == []


def test_robots_429_is_not_treated_as_allowed():
    fetcher = SafeFetcher()
    with patch.object(fetcher, '_raw', return_value=FetchResult('https://real.example/robots.txt', 429, b'')):
        with pytest.raises(FetchError, match='robots'):
            fetcher._check_robots('https://real.example/contact')


def test_source_cooldown_and_results_survive_reopen(service):
    service._record_status('gdelt', RateLimitError('Подождите', retry_after=300))
    product = service.store.ensure_product('кофе')
    path = service.store.path
    service.store.close()
    reopened = Store(path)
    try:
        restored = ResearchService(reopened, service.secrets)
        assert restored.provider_status('gdelt')['status'] == 'Временное ограничение'
        assert reopened.one('SELECT * FROM products')['id'] == product['id']
    finally:
        reopened.close()


@pytest.mark.parametrize('factory', [ExaProvider, FirecrawlProvider, OverpassProvider, WikidataProvider])
def test_malformed_legacy_source_response_is_not_empty_success(factory):
    request = Mock(return_value={})
    provider = factory('key', request) if factory in (ExaProvider, FirecrawlProvider) else factory(request)
    with pytest.raises(InvalidResponseError):
        provider.search('кофе', 'Россия')


def test_generic_rate_exhaustion_is_not_credit_exhaustion():
    with pytest.raises(RateLimitError):
        check_response(429, {'error': 'rate limit exhausted'})


def test_changed_key_still_requires_billing_proof(service):
    service.test_keys['tavily_key'] = 'old-key'
    service.store.set_setting('search.tavily_enabled', True)
    service.store.set_setting('search.free_confirmed', True)
    service._record_status('tavily', InvalidKeyError('Неверный ключ', retry_after=86400))
    assert 'tavily' not in service.available_sources()
    service.test_keys['tavily_key'] = 'new-key'
    assert 'tavily' not in service.available_sources()
    assert 'old-key' not in json.dumps(service.store.query('SELECT * FROM settings'))


def test_source_check_uses_actual_provider_not_cache(service):
    with patch('sales_manager.research.service.json_http', return_value={'elements': []}) as request:
        service.test_provider('overpass')
        service._provider_clock.clear()
        service.test_provider('overpass')
        assert request.call_count == 2
    assert service._force_refresh is False


def test_wikipedia_uses_search_extract_for_broad_buying_directions(service):
    product = service.store.ensure_product('керамическая мембрана')['id']
    first = SearchResult('https://ru.wikipedia.org/wiki/Фильтрация', 'Фильтрация',
                         'Керамическая мембрана используется при очистке промышленных стоков.',
                         'Россия', metadata={'provider': 'mediawiki', 'discovery_urls': ['https://citation.example/']})
    query = {'phase': 'discovery', 'url': first.url, 'result': first.to_dict(), 'country': first.country}
    service._page = Mock(side_effect=AssertionError('Extract already contains the evidence'))
    service._handle(1, product, query, {}, lambda _: None)
    assert query['application_hints'][0][0] == 'очистке промышленных стоков'
    assert service.store.one('SELECT text FROM sources WHERE id=?', (query['source_id'],))['text'] == first.snippet
    service._page.assert_not_called()


def test_overpass_probe_reserves_time_to_try_secondary_after_timeout(service, monkeypatch):
    from threading import Event
    from sales_manager.research import service as research_module

    calls = []

    def bounded_call(slots, name, request, deadline, check_cancel, busy, timeout):
        remaining = deadline - time.monotonic()
        calls.append(remaining)
        if len(calls) == 1:
            raise timeout
        return request()

    response = Mock(return_value={'elements': [
        {'type': 'node', 'id': 42, 'tags': {'name': 'Магазин'}}]})
    monkeypatch.setattr(research_module, '_bounded_call', bounded_call)
    monkeypatch.setattr(research_module, 'json_http', response)
    checked = service.test_provider('overpass', cancel=Event())
    assert not checked.get('failed')
    assert 'результатов: 1' in checked['message']
    assert len(calls) == 2 and all(0 < remaining <= 8 for remaining in calls)
    assert response.call_args.args[1] == 'https://overpass.private.coffee/api/interpreter'


def test_public_catalog_has_automatic_seeds_and_retains_configured_hints(service):
    service.store.set_setting('search.catalog_enabled', True)
    assert 'catalog' in service._providers()
    service.store.set_setting('search.catalog_urls', ['https://catalog.example/companies'])
    assert 'catalog' in service._providers()
    page = {'url': 'https://catalog.example/companies', 'title': 'Компании', 'text': 'Кофе',
            'external_links': ['https://buyer.example/']}
    with patch.object(service, '_page', return_value=page) as fetch:
        assert 'проверено' in service.test_provider('catalog')
    assert fetch.call_args.args[0] == 'https://catalog.example/companies'


def test_source_status_distinguishes_disabled_unconfigured_and_empty(service):
    service.store.set_setting('search.catalog_enabled', False)
    assert service.provider_status('catalog')['status'] == 'Отключён'
    service.store.set_setting('search.catalog_enabled', True)
    assert service.provider_status('catalog')['status'] == 'Не проверен'
    def responds(query, country, limit):
        service._take_request()
        return []
    service._search('overpass', Mock(search=responds), 'кофе', 'Россия', force=True)
    assert service.provider_status('overpass')['status'] == 'Нет результатов'
    def finds(query, country, limit):
        service._take_request()
        return [SearchResult('https://example.org/')]
    service._search('overpass', Mock(search=finds), 'кофе', 'Россия', force=True)
    assert service.provider_status('overpass')['status'] == 'Работает'


def test_available_sources_uses_declared_capabilities(service):
    assert 'comtrade' in service.available_sources('imports')
    assert 'comtrade' not in service.available_sources('companies')
    assert 'overpass' in service.available_sources('companies')
    assert 'overpass' not in service.available_sources('market')
    assert service.available_sources('unknown') == []


def test_directory_discovery_never_makes_directory_a_buyer(service):
    task = {'phase': 'discovery', 'url': 'https://publication.example/story', 'country': 'Россия',
            'query': 'кофе', 'result': SearchResult('https://publication.example/story',
             metadata={'discovery_urls': ['https://buyer.example/', 'http://localhost/']}).to_dict()}
    with patch.object(service, '_page', side_effect=FetchError('Недоступен')), patch.object(service, '_enqueue') as enqueue:
        service._handle(1, 1, task, {}, lambda _: None)
    assert enqueue.call_count == 1
    payload = enqueue.call_args.args[1]
    assert payload['result']['url'] == 'https://buyer.example/'
    assert payload['result']['metadata']['discovered_from'] == task['url']
    assert service.store.query('SELECT * FROM companies') == []


def test_sitemap_contact_discovered_in_first_company_pass_without_paid_search(service):
    product = service.store.ensure_product('кофе')
    service.store.set_setting('search.page_limit', 2)
    def page(url, country):
        contact = url.endswith('/contacts')
        text = 'Магазин кофе в России. Контакты.'
        return {'url': url, 'title': 'Кофе', 'name': 'Компания Кофе', 'text': text,
                'source_id': service.store.put_source(url, 'Кофе', text),
                'links': [], 'emails': ['sales@buyer.ru'] if contact else [], 'phones': [], 'legal_id': ''}
    sitemap = {'url': 'https://buyer.ru/sitemap.xml',
               'text': '<urlset><url><loc>https://buyer.ru/contacts</loc></url></urlset>'}
    with patch.object(service, '_page', side_effect=page), patch.object(service, '_document', return_value=sitemap), patch.object(service, '_json') as api:
        service._company(product['id'], SearchResult('https://buyer.ru/', country='Россия'), False, lambda _: None)
    assert service.store.one('SELECT * FROM company_contacts')['value'] == 'sales@buyer.ru'
    assert service.store.one('SELECT * FROM company_fit')['status'] == 'FIT'
    api.assert_not_called()


def test_rss_rfc_date_becomes_iso_for_staleness_check():
    xml = '<rss><channel><item><title>Спрос на кофе</title><link>https://real.example/</link><pubDate>Tue, 10 Nov 2026 10:00:00 GMT</pubDate></item></channel></rss>'
    assert parse_feed(xml, 'https://feed.example/')[0].published_at == '2026-11-10T10:00:00+00:00'


def test_national_overpass_search_includes_building_ways_and_all_known_roles():
    request = Mock(return_value={'elements': [{'type': 'way', 'id': 42,
        'tags': {'name': 'Пекарня', 'craft': 'bakery'}}]})
    result = OverpassProvider(request).discover('мука', 'Россия', channel='national')
    statement = request.call_args.kwargs['data']['data']
    assert 'nwr' in statement and '["craft"="bakery"]' in statement
    assert '["shop"="bakery"]' in statement and 'area.a' in statement
    assert result[0].metadata['source_url'] == 'https://www.openstreetmap.org/way/42'
    from sales_manager.research.fit_rules import evaluate_fit
    result[0].metadata['structured_source_id'] = 1
    result[0].metadata['structured_text'] = result[0].snippet
    fit = evaluate_fit('мука', [], result[0].metadata, 'Россия')
    assert fit['status'] == 'FIT'
    assert fit['profile']['activities'][0]['source_id'] == 1
