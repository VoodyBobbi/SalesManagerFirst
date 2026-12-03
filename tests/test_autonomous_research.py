"""Autonomous scheduling: finite plans, durable replay and bounded parallel I/O."""
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor

import pytest

from sales_manager.research.providers import ProviderError, QuotaError, RateLimitError, SearchResult, TransientProviderError
from sales_manager.research.service import ADAPTER_MAX_FAILURES, Paused, ResearchService
from sales_manager.research.safe_http import FetchError, FetchResult, SafeFetcher
from sales_manager.storage import Store


@pytest.fixture
def research(tmp_path):
    store = Store(tmp_path / 'jobs.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name: ''))
    yield service
    store.close()


def query(provider, text='кофе'):
    return dict(phase='search', provider=provider, query=text, country='Россия', market=True)


def test_failed_source_is_attempted_once_while_healthy_plan_drains(research):
    broken = Mock(search=Mock(side_effect=QuotaError('Бесплатная квота исчерпана')))
    healthy = Mock(search=Mock(return_value=[]))
    tasks = [query(source, text) for text in ('кофе', 'чай', 'посуда') for source in ('rss2', 'gdelt2')]
    result = research._run('market', None, ['Россия'], tasks,
                           {'rss2': broken, 'gdelt2': healthy}, lambda _: None, None)
    assert result['status'] == 'complete' and result['pending'] == 0
    assert broken.search.call_count == 1 and healthy.search.call_count == 3
    assert result['count'] == 0 and result['reason'] == 'sources_exhausted'
    assert research.store.one('PRAGMA integrity_check')['integrity_check'] == 'ok'


def test_adapter_failure_limit_survives_restarts_without_dropping_healthy_work(tmp_path, monkeypatch):
    monkeypatch.setattr('sales_manager.research.service.MARKET_RETRY_GRACE', 0)
    passed_seconds = 0
    clock = SimpleNamespace(time=lambda: time.time() + passed_seconds, monotonic=time.monotonic)
    monkeypatch.setattr('sales_manager.research.service.time', clock)
    errors = [TransientProviderError('Timeout', retry_after=60), RateLimitError('Slow down', retry_after=60)]
    broken = Mock(search=Mock(side_effect=errors * ADAPTER_MAX_FAILURES))
    healthy = Mock(search=Mock(return_value=[]))
    providers = {'unstable': broken, 'stable': healthy}
    tasks = [query(source, f'товар {number}') for number in range(8) for source in providers]
    path = tmp_path / 'recover.sqlite3'
    saved_run = None
    recovered = False
    for _ in range(ADAPTER_MAX_FAILURES + 2):
        store = Store(path)
        try:
            result = ResearchService(store, SimpleNamespace(get=lambda name: ''))._run(
                'market', None, ['Россия'], tasks, providers, lambda _: None, None, run_id=saved_run)
            if saved_run is not None:
                assert result['run_id'] == saved_run
                recovered = True
            saved_run = result['run_id']
            if result['status'] == 'complete':
                assert result['pending'] == 0 and result['deferred'] == 0
                assert store.one("SELECT COUNT(*) n FROM job_queue WHERE status='skipped'")['n'] > 0
                break
            assert result['status'] == 'paused'
            ready = store.one("""SELECT MIN(ready) ready FROM (
                SELECT MAX(COALESCE(json_extract(payload,'$.ready_at'),0),
                           COALESCE(json_extract(payload,'$.lane_ready_at'),0)) ready
                FROM job_queue WHERE status='deferred')""")['ready']
        finally:
            store.close()
        passed_seconds += max(0, ready - clock.time()) + 1
    assert recovered and result['status'] == 'complete'
    assert broken.search.call_count == ADAPTER_MAX_FAILURES
    assert healthy.search.call_count == 8


def test_cached_response_replayed_after_crash_before_task_commit(research, monkeypatch):
    provider = Mock(search=Mock(return_value=[SearchResult('https://report.example/', 'Рынок кофе')]))
    enqueue = research._enqueue
    crashed = False
    def crash(run_id, payload, **options):
        nonlocal crashed
        if payload['phase'] == 'market_page' and not crashed:
            crashed = True
            raise RuntimeError('Simulated crash before enqueue')
        return enqueue(run_id, payload, **options)
    monkeypatch.setattr(research, '_enqueue', crash)
    with pytest.raises(RuntimeError):
        research._run('market', None, ['Россия'], [query('gdelt')], {'gdelt': provider}, lambda _: None, None)
    run = research.store.one('SELECT id,status FROM job_runs')
    assert run['status'] == 'failed'
    monkeypatch.setattr(research, '_enqueue', enqueue)
    monkeypatch.setattr(research, '_market_evidence', lambda *args: None)
    resumed = research._run('market', None, ['Россия'], [], {'gdelt': provider}, lambda _: None, None)
    assert resumed['run_id'] == run['id'] and resumed['status'] == 'complete'
    calls = [call.args[0] for call in provider.search.call_args_list]
    assert calls.count('кофе') == 1 and len(calls) == len(set(calls))


def test_cached_empty_query_is_reused_across_new_research_runs(research):
    provider = Mock(search=Mock(return_value=[]))
    for _ in range(2):
        result = research._run('market', None, ['Россия'], [query('gdelt')], {'gdelt': provider}, lambda _: None, None)
        assert result['status'] == 'complete'
    calls = [call.args[0] for call in provider.search.call_args_list]
    assert calls.count('кофе') == 1 and len(calls) == len(set(calls))


def test_underrepresented_categories_receive_one_unique_followup_sweep(research, monkeypatch):
    provider = Mock(search=Mock(return_value=[]))
    monkeypatch.setattr(research, '_providers', lambda: {'firecrawl': provider})
    result = research.research_market(['Россия'])
    tasks = [json.loads(row['payload']) for row in research.store.query('SELECT payload FROM job_queue')]
    base = [task for task in tasks if not task.get('followup')]
    extra = [task for task in tasks if task.get('followup')]
    assert base and extra and result['pending'] == 0
    assert 1 <= len(extra) <= 8
    assert any(' OR ' in task['query'] for task in extra)
    assert len({task['query'] for task in tasks}) == len(tasks)
    assert provider.search.call_count == len(tasks)


def test_company_plan_uses_every_web_source_even_when_first_returns_results(research, monkeypatch):
    product = research.store.ensure_product('кофе')
    first = Mock(search=Mock(return_value=[SearchResult('https://one.example/', country='Россия')]))
    second = Mock(search=Mock(return_value=[SearchResult('https://two.example/', country='Россия')]))
    monkeypatch.setattr(research, '_providers', lambda: {'exa': first, 'firecrawl': second})
    monkeypatch.setattr(research, '_company', lambda *args: None)
    result = research.find_companies(product['id'], ['Россия'])
    assert result['status'] == 'complete'
    assert first.search.call_count == second.search.call_count > 0
    pages = research.store.query("SELECT * FROM job_queue WHERE json_extract(payload,'$.phase')='company'")
    assert len(pages) == 2  # repeated source hits do not repeat company crawls


def test_market_pages_run_concurrently_on_distinct_hosts_and_close_connections(research, monkeypatch):
    barrier = threading.Barrier(3, timeout=5)
    threads, closed, guard = set(), set(), threading.Lock()
    original_close = research.store.close
    def read(result, emit):
        research.store.one('SELECT 1')  # create the worker's own connection
        with guard:
            threads.add(threading.get_ident())
        barrier.wait()
    def close():
        with guard:
            closed.add(threading.get_ident())
        original_close()
    monkeypatch.setattr(research, '_market_evidence', read)
    monkeypatch.setattr(research.store, 'close', close)
    tasks = [dict(phase='market_page', result=SearchResult(f'https://host{i}.example/report', country='Россия').to_dict()) for i in range(3)]
    result = research._run('market', None, ['Россия'], tasks, {}, lambda _: None, None)
    assert result['status'] == 'complete' and result['pending'] == 0
    assert len(threads) == 3 and threads <= closed


def test_shutdown_interrupt_preserves_queue_and_next_run_uses_same_id(research):
    provider = Mock(search=Mock(side_effect=[Paused('Shutdown'), []]))
    first = research._run('companies', None, ['Россия'], [query('gdelt')], {'gdelt': provider}, lambda _: None, None)
    assert first['status'] == 'interrupted'
    assert research.store.one('SELECT status FROM job_queue')['status'] == 'pending'
    second = research._run('companies', None, ['Россия'], [], {'gdelt': provider}, lambda _: None, None)
    assert first['run_id'] == second['run_id'] and second['status'] == 'complete'


def test_parallel_reads_share_one_robots_load_and_respect_origin_delay(monkeypatch):
    fetcher = SafeFetcher()
    reads, waits = [], []
    def robots(*args, **kwargs):
        reads.append(args[0])
        return FetchResult(args[0], 200, b'User-agent: *\nCrawl-delay: 1')
    # A fixed monotonic instant guarantees the second reservation must wait;
    # no wall-clock delay is needed for this coordination check.
    monkeypatch.setattr(fetcher, '_raw', robots)
    monkeypatch.setattr('sales_manager.research.safe_http.time.monotonic', lambda: 100.)
    monkeypatch.setattr('sales_manager.research.safe_http.time.sleep', waits.append)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(fetcher._check_robots, ['https://same.example/a', 'https://same.example/b', 'https://same.example/c']))
    assert reads == ['https://same.example/robots.txt']
    assert waits == [1., 1.]


def test_provider_request_starts_are_spaced_without_serializing_http(research, monkeypatch):
    launch = threading.Barrier(3, timeout=5)
    started = threading.Barrier(3, timeout=5)
    times = []
    lock = threading.Lock()

    def http(*args, **kwargs):
        with lock:
            times.append(time.monotonic())
        started.wait()  # All requests can be in flight at the same time.
        return {}

    def request(number):
        launch.wait()
        try:
            return research._json('GET', f'https://provider.example/{number}')
        finally:
            research.store.close()

    monkeypatch.setattr('sales_manager.research.service.json_http', http)
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(request, range(3))) == [{}, {}, {}]
    assert all(second - first >= .29 for first, second in zip(times, times[1:]))


@pytest.mark.parametrize('status', [429, 503])
def test_robots_backoff_is_per_origin_and_retries_after_expiry(status, monkeypatch):
    fetcher = SafeFetcher()
    primary = 'https://same.example/robots.txt'
    other = 'https://other.example/robots.txt'
    reads = []
    instant = 100.0

    def robots(url, *args, **kwargs):
        response = status if url == primary and not reads else 200
        reads.append(url)
        return FetchResult(url, response, b'User-agent: *\nAllow: /')

    monkeypatch.setattr(fetcher, '_raw', robots)
    monkeypatch.setattr('sales_manager.research.safe_http.time.monotonic', lambda: instant)
    with pytest.raises(FetchError, match='временно недоступен'):
        fetcher._check_robots('https://same.example/first')
    instant += 30
    with pytest.raises(FetchError, match='временно недоступен'):
        fetcher._check_robots('https://same.example:443/second')
    fetcher._check_robots('https://other.example/first')
    assert reads == [primary, other]
    instant += 30
    fetcher._check_robots('https://same.example/third')
    assert reads == [primary, other, primary]


def test_gdelt_followups_use_product_translations_and_do_not_repeat_base_query(research, monkeypatch):
    provider = Mock(search=Mock(return_value=[]))
    monkeypatch.setattr(research, '_providers', lambda: {'gdelt': provider})
    result = research.research_market(['Россия'])
    tasks = [json.loads(row['payload']) for row in research.store.query('SELECT payload FROM job_queue')]
    extra = [task for task in tasks if task.get('followup')]
    assert result['status'] == 'complete' and extra
    from sales_manager.research.providers import GDELTProvider
    assert all(GDELTProvider.product_topic(task['query']) for task in extra)
    assert len({task['query'] for task in tasks}) == len(tasks)


def test_gdelt_adds_translated_emerging_goods_to_saved_run_once(research, monkeypatch):
    from sales_manager.research.providers import GDELTProvider
    from sales_manager.storage import now

    store = research.store
    countries = ['Казахстан', 'Россия']
    run_id = store.execute('INSERT INTO job_runs(kind,status,created_at,updated_at) VALUES(?,?,?,?)',
                           ('market', 'running', now(), now()))
    store.set_setting(f'research.followups.v2.{run_id}', ['gdelt'])
    for name in ('криостат', 'оптический гироскоп', 'флюксорезонатор'):
        research._market_evidence(SearchResult(f'https://publisher.test/{name}', '',
            f'В Казахстане вырос спрос на {name}.', published_at=now(),
            metadata={'official_statistics': True, 'product': name}), lambda _: None)
    request = Mock(return_value={'articles': []})
    provider = GDELTProvider(request)

    assert research._market_followups(run_id, countries, {'gdelt': provider}, set())
    assert not research._market_followups(run_id, countries[::-1], {'gdelt': provider}, set())
    tasks = [json.loads(row['payload']) for row in store.query('SELECT payload FROM job_queue')]
    assert len(tasks) == 2
    assert {provider.topic_for(task['query']) for task in tasks} == {
        'cryostat OR cryostats', '"optical gyroscope" OR "optical gyroscopes"'}
    for task in tasks:
        research._search('gdelt', provider, task['query'], '', selected_countries=countries)
    research._search('gdelt', provider, 'криостат', '', selected_countries=countries[::-1])
    assert request.call_count == 2
    assert all('Kazakhstan' in call.kwargs['params']['query'] and 'Russia' in call.kwargs['params']['query']
               for call in request.call_args_list)


def test_explicit_market_recovery_selects_requested_run_among_same_countries(research, monkeypatch):
    signature = json.dumps(['Россия'], ensure_ascii=False)
    from sales_manager.storage import now
    run_ids = [research.store.execute('INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)',
        ('market', 'interrupted', signature, now(), now())) for _ in range(2)]
    provider = Mock(search=Mock(return_value=[]))
    monkeypatch.setattr(research, '_providers', lambda: {'gdelt': provider})
    result = research.resume_market(run_ids[0], ['Россия'])
    assert result['run_id'] == run_ids[0] and result['status'] == 'complete'
    assert research.store.one('SELECT status FROM job_runs WHERE id=?', (run_ids[1],))['status'] == 'interrupted'


def test_recovery_rejects_mixed_scope_and_skips_stale_foreign_tasks(research, monkeypatch):
    from sales_manager.storage import now

    def save(countries):
        return research.store.execute(
            'INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)',
            ('market', 'interrupted', json.dumps(countries, ensure_ascii=False), now(), now()))

    mixed = save(['Россия', 'Германия'])
    with pytest.raises(ValueError):
        research.resume_market(mixed, ['Россия'])
    assert research.store.one('SELECT status FROM job_runs WHERE id=?', (mixed,))['status'] == 'interrupted'

    run_id = save(['Россия'])
    foreign = {'phase': 'search', 'provider': 'gdelt', 'query': 'foreign-only',
               'country': 'Германия', 'market': True}
    research._enqueue(run_id, foreign)
    provider = Mock(search=Mock(return_value=[]))
    monkeypatch.setattr(research, '_providers', lambda: {'gdelt': provider})
    result = research.resume_market(run_id, ['Россия'])
    assert result['status'] == 'complete'
    row = research.store.one("SELECT status FROM job_queue WHERE run_id=? AND json_extract(payload,'$.query')=?",
                             (run_id, foreign['query']))
    assert row['status'] == 'skipped'
    assert all(call.args[0] != foreign['query'] for call in provider.search.call_args_list)


def test_configured_sources_include_cooldown_so_ui_can_start_exhaustion_summary(research, monkeypatch):
    import time
    monkeypatch.setattr(research, '_providers', lambda: {'gdelt': Mock()})
    research.store.set_setting('search.gdelt_status', dict(status='Ограничение', retry_until=time.time() + 60))
    assert research.available_sources('market') == []
    assert research.configured_sources('market') == ['gdelt']
