"""Independent providers obey persisted server limits and local cancellation."""
import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from sales_manager.research import service as module
from sales_manager.research.providers import (GDELT_URL, OVERPASS_ENDPOINTS, WIKIDATA_URL,
    LocalCapacityError, OverpassProvider, ProviderError, RateLimitError, TransientProviderError)
from sales_manager.research.safe_http import FetchResult, TransientFetchError
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store, now


@pytest.fixture
def service(tmp_path):
    store = Store(tmp_path / 'sources.sqlite3')
    try:
        yield ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    finally:
        store.close()


def test_refused_task_keeps_lane_delay_without_retrying_rejected_input(service):
    db = service.store
    service._active_kind = 'market'
    service._market_cooldown = {}
    service._market_adapter_failures = Counter()
    run = service._active_run_id = db.execute(
        "INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES('market','running','[]',?,?)",
        (now(), now()))
    task = dict(phase='search', provider='mediawiki', query='бумага')
    key = db.execute("INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,'denied',?,'running')",
                     (run, json.dumps(task)))
    lane = ('adapter', 'mediawiki')
    exc = ProviderError('Доступ запрещён', retry_after=180, reason='user_agent_rejected')
    exc.http_status, exc.server_retry_after = 403, 180
    before = time.time()
    assert not service._market_queue_failure(dict(id=key, _lane=lane), task, 'mediawiki', exc, set())
    row = db.one("SELECT payload,status FROM job_queue WHERE id=?", (key,))
    saved = json.loads(row['payload'])
    assert row['status'] == 'failed' and saved['outcome'] == 'rejected' and 'ready_at' not in saved
    assert service._market_cooldown == {lane: saved['lane_ready_at']}
    assert saved['lane_ready_at'] >= before + 180


@pytest.mark.parametrize('bad', [None, 'stale', [], {'retry_until': 'tomorrow'},
                                 {'retry_until': [], 'failures': 'n/a'}])
def test_bad_old_pause_does_not_block_recovery(service, monkeypatch, bad):
    service.store.set_setting('search.gdelt_pause', bad)
    assert service.provider_status('gdelt')['status'] == 'Не проверен'
    monkeypatch.setattr(service, '_request_json', lambda *_args, **_kw: {'articles': []})
    assert service._json('GET', GDELT_URL) == {'articles': []}


@pytest.mark.parametrize('reason,minimum', [('network_error', 30), ('http_server_error', 300),
                                            ('gdelt_rate_limit', 300)])
def test_gdelt_backoff_separates_causes_and_recovers(service, monkeypatch, reason, minimum):
    error = RateLimitError if reason == 'gdelt_rate_limit' else TransientProviderError
    refused = error('занят', retry_after=2, reason=reason)
    call = Mock(side_effect=[refused, error('занят', retry_after=2, reason=reason), {'articles': []}])
    monkeypatch.setattr(service, '_request_json', call)
    for count in (1, 2):
        with pytest.raises(error):
            service._json('GET', GDELT_URL)
        pause = service.store.get_setting('search.gdelt_pause')
        assert pause['failures'] == count and pause['rate_limited'] == (error == RateLimitError)
        assert pause['retry_until'] - time.time() == pytest.approx(count * minimum, abs=1)
        with pytest.raises(error) as deferred:
            service._json('GET', GDELT_URL)
        assert deferred.value.cooldown_active and call.call_count == count
        service.store.set_setting('search.gdelt_pause', {**pause, 'retry_until': time.time() - 1})
    assert service._json('GET', GDELT_URL) == {'articles': []}
    assert service.store.get_setting('search.gdelt_pause') == {}


@pytest.mark.parametrize('url', [GDELT_URL, *OVERPASS_ENDPOINTS, WIKIDATA_URL])
def test_local_pool_or_deadline_is_never_an_outage(service, monkeypatch, url):
    monkeypatch.setattr(service, '_request_json', Mock(side_effect=LocalCapacityError('локальный срок')))
    with pytest.raises(LocalCapacityError):
        service._json('GET', url)
    assert not service.store.query("SELECT key FROM settings WHERE key LIKE 'search.%pause%' "
                                   "OR key LIKE 'search.overpass_mirror.%'")


def test_same_endpoint_cannot_dispatch_behind_a_rate_limited_probe(service, monkeypatch):
    peer = ResearchService(service.store, service.secrets)
    entered, finish = threading.Event(), threading.Event()

    def request(*args, **kwargs):
        entered.set()
        assert finish.wait(3)
        raise RateLimitError('rate limit', retry_after=85, reason='http_rate_limit')

    def attempt(reader):
        try:
            with pytest.raises(RateLimitError) as error:
                reader._json('GET', WIKIDATA_URL, params={'action': 'query'})
            return error.value
        finally:
            reader.store.close()

    monkeypatch.setattr(service, '_request_json', request)
    monkeypatch.setattr(peer, '_request_json', Mock(side_effect=AssertionError('early request')))
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(attempt, service)
        assert entered.wait(3)
        second = pool.submit(attempt, peer)
        finish.set()
        assert not first.result().cooldown_active
        delayed = second.result()
        assert delayed.cooldown_active and 82 <= delayed.retry_after <= 85
    assert not peer._request_json.called
    service.store.set_setting('search.endpoint_pause.www.wikidata.org', {'retry_until': time.time() - 1})
    monkeypatch.setattr(peer, '_request_json', Mock(return_value={'query': {'search': []}}))
    assert peer._json('GET', WIKIDATA_URL)['query']['search'] == []
    assert service.store.get_setting('search.endpoint_pause.www.wikidata.org') == {}


def test_overpass_uses_available_mirror_and_reopens_at_earliest_deadline(service, monkeypatch):
    def setting(endpoint):
        return 'search.overpass_mirror.' + urlsplit(endpoint).hostname
    primary, secondary = OVERPASS_ENDPOINTS
    request = Mock(side_effect=[TransientProviderError('dispatcher', retry_after=120,
                                reason='overpass_backend_unavailable'), {'elements': []}])
    monkeypatch.setattr(module, 'json_http', request)
    assert service._providers()['overpass'].probe() == []
    assert [row.args[1] for row in request.call_args_list] == [primary, secondary]
    assert service.store.get_setting(setting(primary))['reason'] == 'overpass_backend_unavailable'
    assert service.provider_status('overpass').get('retry_until', 0) <= time.time()
    due = time.time() + 8
    service.store.set_setting(setting(secondary), {'retry_until': due, 'rate_limited': True})
    reopened = ResearchService(service.store, service.secrets)
    state = reopened.provider_status('overpass')
    assert state['retry_until'] == due and state['status'] == RateLimitError.status
    provider = reopened._providers()['overpass']
    with pytest.raises(RateLimitError) as limited:
        provider.probe()
    assert limited.value.cooldown_active and 0 < limited.value.retry_after <= 8.1
    assert request.call_count == 2
    service.store.set_setting(setting(secondary), {'retry_until': time.time() - 1})
    monkeypatch.setattr(reopened, '_request_json', Mock(return_value={'elements': []}))
    probe = reopened.test_provider('overpass', cancel=threading.Event())
    assert probe['settings']['search.overpass_status']['status'] == 'Нет результатов'
    assert reopened._request_json.call_args.args[1] == secondary
    assert service.store.get_setting(setting(secondary)) == {}


def test_active_mirror_pause_is_never_extended_by_check():
    invoke = Mock(side_effect=TransientProviderError('waiting', retry_after=3, cooldown_active=True))
    provider = OverpassProvider(invoke)
    with pytest.raises(TransientProviderError):
        provider.probe()
    assert 0 < provider.retry_delay() <= 3


def test_research_and_probes_share_crawl_delay_and_server_pause(service, monkeypatch):
    peer = ResearchService(service.store, service.secrets)
    assert peer.fetcher is not service.fetcher and peer._cancel is not service._cancel
    root = 'https://survey.example/'
    request = Mock(side_effect=[(200, {}, b'User-agent: *\nCrawl-delay: 3'),
                                (200, {'content-type': 'text/html'}, b'ok')])
    monkeypatch.setattr(service.fetcher, '_request', request)
    assert service.fetcher.fetch(root).content == b'ok'
    waited = []
    monkeypatch.setattr(peer.fetcher, '_wait', waited.append)
    peer.fetcher._check_robots(root + 'market')
    assert 2 <= waited[0] <= 3
    with pytest.raises(TransientFetchError):
        peer.fetcher._status_error(FetchResult(root, 429, b'', 'text/html', retry_after=45), 'Источник', 'пауза')
    with pytest.raises(TransientFetchError) as blocked:
        service.fetcher.fetch(root)
    assert 43 <= blocked.value.retry_after <= 45 and request.call_count == 2


def test_catalog_diagnostic_does_not_save_production_pages(service, monkeypatch):
    root = service._providers()['catalog'].urls[0]
    page = '<title>Каталог</title><p>Карточки организаций</p><a href="/company/123">Организация</a>'
    monkeypatch.setattr(service.fetcher, 'fetch', lambda url: FetchResult(url, 200, page.encode(), 'text/html'))
    service._probe_deadline = time.monotonic() + 10
    service._operation.probe_settings = {}
    result = service._page(root, '')
    assert result['title'] == 'Каталог' and 'source_id' not in result
    assert not service.store.query("SELECT * FROM sources") and not service.store.query("SELECT * FROM cache")
