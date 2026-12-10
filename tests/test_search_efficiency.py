"""Search coverage and durable queue behavior with identical controlled inputs."""
import json
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from sales_manager.research.providers import PublicPagesProvider, RateLimitError, SearchResult
from sales_manager.research.service import MarketPassLimit, RSS_PAGE_BATCH, ResearchService
from sales_manager.storage import Store, now


def test_gdelt_pause_survives_new_service_without_another_request(tmp_path, monkeypatch):
    store = Store(tmp_path / 'gdelt.sqlite3')
    try:
        secrets = SimpleNamespace(get=lambda name, default='': default)
        url = 'https://api.gdeltproject.org/api/v2/doc/doc'
        first = ResearchService(store, secrets)
        second = ResearchService(store, secrets)
        def limited(*args, **kwargs):
            raise RateLimitError('Сервер ограничил частоту.', retry_after=600)
        monkeypatch.setattr(first, '_request_json', limited)
        monkeypatch.setattr(second, '_request_json', lambda *args, **kwargs: pytest.fail('GDELT call during pause'))
        with pytest.raises(RateLimitError):
            first._json('GET', url, params={'query': 'first'})
        with pytest.raises(RateLimitError) as error:
            second._json('GET', url, params={'query': 'second'})
        assert 590 < error.value.retry_after <= 600
    finally:
        store.close()


def test_market_expands_each_distinct_supported_prospect_without_repeating(tmp_path, monkeypatch):
    from sales_manager.research import service as module

    store = Store(tmp_path / 'prospects.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    try:
        run = store.execute("INSERT INTO job_runs(kind,status,created_at,updated_at) VALUES('market','running',?,?)",
                            (now(), now()))
        store.execute("INSERT INTO job_queue(run_id,task_key,status,payload) VALUES(?,?,'done',?)",
                      (run, 'article', json.dumps({'phase': 'market_page', 'result': {
                          'metadata': {'market_source_id': 7}}})))
        products = ('кофе', 'бумага', 'рулонная штора', 'литиевый аккумулятор')
        monkeypatch.setattr(module, 'market_ranking', lambda *args, **kwargs: {
            'rows': [], 'unscored_groups': [{'name': product, 'index_inputs': [{
                'country': 'Россия', 'activity_sources': [7], 'contradictory': False}]} for product in products],
        })
        providers = {'exa': object()}
        for _ in products:
            assert service._confirm_discovered_market_signals(run, ['Россия'], providers, set())
        assert not service._confirm_discovered_market_signals(run, ['Россия'], providers, set())
        payloads = [json.loads(row['payload']) for row in store.query(
            "SELECT payload FROM job_queue WHERE json_extract(payload,'$.phase')='search'")]
        assert {task['confirmation_product'] for task in payloads} == set(products)
    finally:
        store.close()


def test_ten_ranked_products_can_still_use_another_confirmation_provider(tmp_path, monkeypatch):
    from sales_manager.research import service as module

    store = Store(tmp_path / 'ten.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda key, default='': default))
    try:
        run = store.execute("INSERT INTO job_runs(kind,status,created_at,updated_at) VALUES('market','running',?,?)",
                            (now(), now()))
        rows = [{'name': f'Товар {i}', 'index_inputs': [{'country': 'Россия', 'index': 65,
                     'exact_corroborated': i != 0}]} for i in range(10)]
        monkeypatch.setattr(module, 'market_ranking', lambda *a, **k: {'rows': rows, 'unscored_groups': []})
        providers = dict(exa=object(), tavily=object())
        for _ in range(3):
            assert service._confirm_discovered_market_signals(run, ['Россия'], providers, set())
            assert not service._confirm_discovered_market_signals(run, ['Россия'], providers, set())
            store.execute("UPDATE job_queue SET status='done' WHERE run_id=? AND status='pending'", (run,))
        assert not service._confirm_discovered_market_signals(run, ['Россия'], providers, set())
        tasks = [json.loads(row['payload']) for row in store.query('SELECT payload FROM job_queue')]
        assert {task['provider'] for task in tasks} == set(providers)
        assert len({(task['provider'], task['query']) for task in tasks}) == 3
        assert all(task['confirmation_product'] == 'Товар 0' for task in tasks)
    finally:
        store.close()


def test_category_queries_continue_between_large_feed_batches(tmp_path, monkeypatch):
    store = Store(tmp_path / 'market.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    events = []
    second_query = threading.Event()
    stamp = datetime.now(timezone.utc).isoformat()

    class Feed:
        last_errors = {}

        def discover(self, country, limit=None):
            return [SearchResult(f'https://publisher{i}.example/report', 'Спрос растёт',
                                 'В России растёт спрос на товары.', country, stamp)
                    for i in range(24)]

    class Search:
        key = ''

        def search(self, query, country, limit=10):
            events.append(('search', query))
            if len(events) == 2:
                second_query.set()
            return []

    def observe(result, _emit):
        assert second_query.wait(2), 'category discovery stalled behind articles'
        events.append(('page', result.url))

    monkeypatch.setattr(service, '_providers', lambda: {'rss': Feed(), 'firecrawl': Search()})
    monkeypatch.setattr(service, '_market_evidence', observe)
    monkeypatch.setattr(service, '_market_followups', lambda *args: False)
    try:
        result = service.research_market(['Россия'])
        assert second_query.is_set()
        assert sum(stage == 'page' for stage, _ in events) == 24
        assert sum(kind == 'page' for kind, _ in events) == 24
        assert result['pending'] == 0
        assert result['successful_sources'] == ['rss']
        queries = [value for kind, value in events if kind == 'search']
        assert len(queries) == len(set(queries))
        assert not any('смартфон ноутбук' in query for query in queries)
    finally:
        store.close()


def test_market_queue_deduplicates_tracking_variants_across_country_searches(tmp_path):
    store = Store(tmp_path / 'queue.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    run = store.execute('INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)',
                        ('market', 'running', json.dumps(['Россия', 'Казахстан']), now(), now()))
    try:
        for url, country in [('https://publisher.example/report?id=7&utm_source=rss#top', 'Россия'),
                             ('https://publisher.example/report?id=7', 'Казахстан'),
                             ('https://publisher.example/report?id=8', 'Россия')]:
            result = SearchResult(url, country=country, metadata={'selected_countries': ['Россия', 'Казахстан']})
            service._enqueue(run, {'phase': 'market_page', 'result': result.to_dict()})
        assert store.one('SELECT COUNT(*) n FROM job_queue')['n'] == 2
    finally:
        store.close()


def test_fixed_procurement_pages_are_scanned_once_for_all_selected_countries(tmp_path, monkeypatch):
    store = Store(tmp_path / 'procurement.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    calls, seen = [], []

    class Procurement:
        def search(self, query, country, limit=10):
            calls.append((query, country))
            return [SearchResult('https://procurement.example/notices', country=country)]

    monkeypatch.setattr(service, '_providers', lambda: {'procurement': Procurement()})
    monkeypatch.setattr(service, '_market_evidence', lambda result, emit: seen.append(result))
    try:
        result = service.research_market(['Россия', 'Казахстан', 'Беларусь'])
        assert result['pending'] == 0
        assert calls == [('закупки товаров', '')]
        assert len(seen) == 1
        assert seen[0].metadata['selected_countries'] == ['Россия', 'Казахстан', 'Беларусь']
    finally:
        store.close()


def test_procurement_resume_reads_every_configured_url(tmp_path, monkeypatch):
    store = Store(tmp_path / 'procurement.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    urls = [f'https://procurement.example/notice/{i}' for i in range(12)]
    seen, reads = [], []
    stopped = False
    def fetch(url, country):
        nonlocal stopped
        if len(reads) == 3 and not stopped:
            stopped = True
            raise MarketPassLimit('time_limit', 'Исчерпан бюджет.')
        reads.append(url)
        return {'url': url, 'title': 'Закупки принтеров', 'text': 'В России закупили принтеры.'}
    def observe(result, emit):
        seen.append(result.url)
    monkeypatch.setattr('sales_manager.research.public_sources.PUBLIC_SEEDS', {})
    adapter = PublicPagesProvider('procurement', urls + [urls[-1]], fetch)
    monkeypatch.setattr(service, '_providers', lambda: {'procurement': adapter})
    monkeypatch.setattr(service, '_market_evidence', observe)
    try:
        first = service.research_market(['Россия', 'Казахстан'])
        assert first['status'] == 'interrupted' and len(reads) == 3 and set(reads) <= set(urls)
        second = service.resume_market(first['run_id'], ['Россия', 'Казахстан'])
        assert second['status'] == 'complete' and second['pending'] == 0
        assert sorted(reads) == sorted(seen) == sorted(urls)
    finally:
        store.close()


def test_rss_can_recover_saved_publications_after_a_guard_limit(tmp_path, monkeypatch):
    store = Store(tmp_path / 'feeds.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    stamp = datetime.now(timezone.utc).isoformat()
    urls = [f'https://publisher.example/{i}' for i in range(RSS_PAGE_BATCH + 5)]
    discover_calls, seen = [], []

    class Feed:
        last_errors = {}
        def discover(self, country, limit=None):
            discover_calls.append(country)
            return [SearchResult(url, 'Спрос на кофе растёт в России', '', country, stamp) for url in urls]

    stopped = False
    def observe(result, emit):
        nonlocal stopped
        if len(seen) == 2 and not stopped:
            stopped = True
            raise MarketPassLimit('time_limit', 'Исчерпан бюджет.')
        seen.append(result.url)

    monkeypatch.setattr(service, '_providers', lambda: {'rss': Feed()})
    monkeypatch.setattr(service, '_market_evidence', observe)
    try:
        first = service.research_market(['Россия'])
        assert first['status'] == 'interrupted'
        queued_pages = store.one("""SELECT COUNT(*) n FROM job_queue
            WHERE run_id=? AND status='pending' AND json_extract(payload,'$.phase')='market_page'""",
            (first['run_id'],))['n']
        assert queued_pages + first['rss_remaining'] == len(urls) - 2
        second = service.resume_market(first['run_id'], ['Россия'])
        assert second['status'] == 'complete' and second['pending'] == 0
        assert seen == urls and discover_calls == ['Россия']
    finally:
        store.close()


def test_new_product_page_precedes_repeated_reports_under_operation_budget(tmp_path, monkeypatch):
    store = Store(tmp_path / 'diversity.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    cancel = threading.Event()
    reads = []
    stamp = datetime.now(timezone.utc).isoformat()
    compressor_queued = threading.Event()
    enqueue = service._enqueue

    def enqueue_task(run_id, task, **options):
        queued = enqueue(run_id, task, **options)
        if task.get('result', {}).get('url') == 'https://publisher.example/compressors':
            compressor_queued.set()
        return queued

    class Feed:
        last_errors = {}

        def discover(self, country, limit=None):
            assert compressor_queued.wait(4)
            return [SearchResult(f'https://publisher.example/phones/{i}', 'Смартфон',
                                 'В России вырос спрос на смартфоны.', country, stamp) for i in range(20)]

    class Search:
        key = ''

        def search(self, query, country, limit=10):
            return [SearchResult('https://publisher.example/compressors', 'Компрессор',
                                 'В России вырос спрос на компрессоры.', country, stamp)]

    def read(result, emit):
        reads.append(result.url)
        if len(reads) == 3:
            cancel.set()

    monkeypatch.setattr(service, '_providers', lambda: {'rss': Feed(), 'firecrawl': Search()})
    monkeypatch.setattr(service, '_enqueue', enqueue_task)
    monkeypatch.setattr(service, '_market_evidence', read)
    try:
        result = service.research_market(['Россия'], cancel=cancel)
        assert result['status'] == 'interrupted'
        assert len(reads) == 3
        assert 'https://publisher.example/compressors' in reads
        assert result['pending'] > 0  # Unread reports remain resumable.
    finally:
        store.close()


def test_exa_company_search_uses_the_full_public_result_page(tmp_path, monkeypatch):
    from sales_manager.research.providers import ExaProvider

    store = Store(tmp_path / 'exa-limit.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    seen = []
    monkeypatch.setattr(service, '_search', lambda name, provider, query, country, limit=10, **kwargs:
                        seen.append(limit) or [])
    try:
        task = {'phase': 'search', 'provider': 'exa', 'query': 'мука пекарня Россия', 'country': 'Россия'}
        service._handle(1, 1, task, {'exa': ExaProvider('')}, lambda _: None)
        assert seen == [5]
    finally:
        store.close()


@pytest.mark.parametrize(('category', 'known', 'missing'), [
    ('электроника', 'смартфон', ['ноутбук', 'планшет', 'монитор', 'наушники']),
    ('оборудование', 'компрессор', ['электродвигатель', 'станок', 'конвейер']),
    ('потребительские товары', 'кофе', ['чай', 'молоко', 'сыр', 'рыба']),
])
def test_one_product_does_not_close_category_and_empty_sweep_is_not_repeated(
        tmp_path, monkeypatch, category, known, missing):
    store = Store(tmp_path / 'followup.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    run = store.execute('INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)',
                        ('market', 'running', json.dumps(['Россия']), now(), now()))
    monkeypatch.setattr('sales_manager.research.service.CATEGORIES', {category: [known, *missing]})
    service._market_evidence(SearchResult('https://publisher.test/known', '',
        f'В России за {now()[:7]} продажи товара «{known}» выросли на 15%.', published_at=now(),
        metadata={'official_statistics': True, 'product': known}), lambda _: None)
    try:
        assert service._market_followups(run, ['Россия'], {'firecrawl': object()}, set())
        tasks = [json.loads(row['payload']) for row in store.query('SELECT payload FROM job_queue')]
        queries = ' '.join(task['query'] for task in tasks)
        assert all('"' + name + '"' in queries for name in missing)
        assert '"' + known + '"' not in queries
        assert len(tasks) == (len(missing) + 2) // 3
        assert not service._market_followups(run, ['Россия'], {'firecrawl': object()}, set())
        assert store.one('SELECT COUNT(*) n FROM job_queue')['n'] == len(tasks)
    finally:
        store.close()
