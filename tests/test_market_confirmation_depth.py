"""Confirmation depth is separate from discovery expansion and has its own budget."""
import json
import time
from collections import Counter
from datetime import datetime, timezone
from types import SimpleNamespace

from sales_manager.research import service as module
from sales_manager.research.providers import RSSProvider, SearchResult
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store, now


def make_service(tmp_path, monkeypatch, rows):
    store = Store(tmp_path / 'confirmation.sqlite3')
    research = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    run = store.execute("INSERT INTO job_runs(kind,status,created_at,updated_at) VALUES('market','running',?,?)",
                        (now(), now()))
    ranking = {'rows': rows, 'unscored_groups': []}
    monkeypatch.setattr(module, 'market_ranking', lambda *args, **kwargs: ranking)
    return store, research, run


def confirmation_tasks(store):
    return [row for row in store.query("""SELECT payload FROM job_queue
        WHERE json_extract(payload,'$.followup')='confirm_signal'""")]


def test_confirmation_is_not_new_discovery_and_is_not_deferred_by_the_limit():
    assert not ResearchService._fresh_discovery_task(
        {'phase': 'search', 'provider': 'exa', 'query': 'x', 'followup': 'confirm_signal'})
    assert ResearchService._fresh_discovery_task({'phase': 'search', 'provider': 'exa', 'query': 'x'})
    assert not ResearchService._fresh_discovery_task(
        {'phase': 'search', 'provider': 'rss', 'query': 'x', 'rss_remaining': [],
         'cursor': 0, 'rss_input': 'index'})
    assert not ResearchService._fresh_discovery_task(
        {'phase': 'search', 'provider': 'exa', 'query': 'x', 'followup': 'confirm_signal'},
        'request_limit')
    # A wall-clock limit is not a discovery limit: the pass closes and the
    # confirmation work remains saved for the background continuation.
    assert ResearchService._fresh_discovery_task(
        {'phase': 'search', 'provider': 'exa', 'query': 'x', 'followup': 'confirm_signal'},
        'time_limit')


def test_reprints_of_one_statistic_are_still_a_thin_market(tmp_path, monkeypatch):
    rows = [{'name': 'Товар', 'index_inputs': [{
        'country': 'Россия', 'index': 65, 'independent_publishers': 2,
        'independent_events': 1, 'activity_sources': []}]}]
    store, research, run = make_service(tmp_path, monkeypatch, rows)
    try:
        assert research._confirm_discovered_market_signals(run, ['Россия'], {'exa': object()}, set())
        tasks = [json.loads(row['payload']) for row in confirmation_tasks(store)]
        assert [task['confirmation_product'] for task in tasks] == ['Товар']
        assert not research._confirm_discovered_market_signals(run, ['Россия'], {'exa': object()}, set())
        store.execute("UPDATE job_queue SET status='done' WHERE run_id=?", (run,))
        assert research._confirm_discovered_market_signals(run, ['Россия'], {'exa': object()}, set())
        first, alternative = [json.loads(row['payload']) for row in confirmation_tasks(store)]
        assert first['query'] != alternative['query']
        assert all(task['country'] == 'Россия' for task in (first, alternative))
        assert not research._confirm_discovered_market_signals(run, ['Россия'], {'exa': object()}, set())
    finally:
        store.close()


def test_estimated_reprint_does_not_replace_a_second_exact_publisher(tmp_path, monkeypatch):
    rows = [{'name': 'Мука', 'index_inputs': [{
        'country': 'Россия', 'index': 65, 'independent_publishers': 2, 'independent_events': 2,
        'exact_publishers': 1, 'exact_events': 2, 'activity_sources': [1, 2],
        'evidence_publishers': ['office.example', 'news.example'],
        'exact_evidence_publishers': ['office.example']}]}]
    store, research, run = make_service(tmp_path, monkeypatch, rows)
    try:
        assert research._confirm_discovered_market_signals(run, ['Россия'], {'exa': object()}, set())
        task, = [json.loads(row['payload']) for row in confirmation_tasks(store)]
        assert task['confirmation_product'] == 'Мука'
        assert task['exclude_domains'] == ['office.example']
    finally:
        store.close()


def test_confirmation_budget_is_bounded_even_with_many_thin_goods(tmp_path, monkeypatch):
    rows = [{'name': f'Товар {index}', 'index_inputs': [{
        'country': 'Россия', 'index': 65, 'independent_publishers': 1,
        'independent_events': 1, 'activity_sources': []}]} for index in range(10)]
    store, research, run = make_service(tmp_path, monkeypatch, rows)
    try:
        providers = {'exa': object(), 'tavily': object()}
        for _ in range(30):
            research._confirm_discovered_market_signals(run, ['Россия'], providers, set())
            store.execute("UPDATE job_queue SET status='done' WHERE run_id=?", (run,))
        assert len(confirmation_tasks(store)) == module.MARKET_CONFIRMATION_LIMIT
    finally:
        store.close()


def test_confirmation_earns_more_budget_only_from_new_exact_target_facts(tmp_path, monkeypatch):
    rows = [{'name': f'Товар {index}', 'index_inputs': [dict(country='Россия', index=65,
             independent_publishers=1, independent_events=1, activity_sources=[])]} for index in range(10)]
    store, research, run = make_service(tmp_path, monkeypatch, rows)
    try:
        providers = {'exa': object(), 'tavily': object()}
        for _ in range(module.MARKET_CONFIRMATION_LIMIT):
            assert research._confirm_discovered_market_signals(run, ['Россия'], providers, set())
            store.execute("UPDATE job_queue SET status='done' WHERE run_id=?", (run,))
        assert not research._confirm_discovered_market_signals(run, ['Россия'], providers, set())
        task = json.loads(confirmation_tasks(store)[0]['payload'])
        product = store.ensure_product(task['confirmation_product'])
        source = store.put_source('https://new-confirmation.example/report', 'Отчёт', 'Измерение', now())
        research._enqueue(run, {'phase': 'market_page', 'result': SearchResult(
            'https://new-confirmation.example/report', 'Отчёт', metadata={
                'market_source_id': source, 'signal_confirmation': product['name'],
                'signal_confirmation_country': 'Россия', 'signal_confirmation_adapter': task['provider'],
                'signal_confirmation_key': 'one-query',
            }).to_dict()})
        store.execute("UPDATE job_queue SET status='done' WHERE task_key LIKE 'market_page:%'")
        store.execute('''INSERT INTO market_observations(product_id,source_id,metric,value,unit,period,country,
            published_at,excerpt,measured,event_key,created_at,approximate)
            VALUES(?,?,'sales_growth',10,'percent',?,'Россия',?,'Измерение',1,'new-event',?,1)''',
            (product['id'], source, str(datetime.now(timezone.utc).year), now(), now()))
        assert not research._confirm_discovered_market_signals(run, ['Россия'], providers, set())
        store.execute("UPDATE market_observations SET approximate=0 WHERE event_key='new-event'")
        assert research._confirm_discovered_market_signals(run, ['Россия'], providers, set())
        assert research._confirm_discovered_market_signals(run, ['Россия'], providers, set())
        assert not research._confirm_discovered_market_signals(run, ['Россия'], providers, set())
    finally:
        store.close()


def test_confirmation_uses_alternative_while_preferred_lane_is_cooling(tmp_path, monkeypatch):
    rows = [{'name': 'Мука', 'index_inputs': [dict(country='Узбекистан', index=65,
             independent_publishers=1, independent_events=1, activity_sources=[])]}]
    store, research, run = make_service(tmp_path, monkeypatch, rows)
    try:
        research._market_cooldown = {('adapter', 'exa'): time.time() + 300}
        research._market_metrics = {'useful': Counter(exa=12), 'counts': Counter()}
        providers = {'exa': object(), 'rss': SimpleNamespace(search=lambda: None)}
        assert research._confirm_discovered_market_signals(run, ['Узбекистан'], providers, set())
        task, = [json.loads(row['payload']) for row in confirmation_tasks(store)]
        assert task['provider'] == 'rss'
    finally:
        store.close()


def test_confirmation_falls_back_when_web_query_already_ran(tmp_path, monkeypatch):
    rows = [{'name': 'Мука', 'index_inputs': [{
        'country': 'Узбекистан', 'index': 65, 'independent_publishers': 1,
        'independent_events': 1, 'activity_sources': []}]}]
    store, research, run = make_service(tmp_path, monkeypatch, rows)
    try:
        countries = ['Россия', 'Узбекистан']
        original_enqueue = research._enqueue

        def enqueue(run_id, task):
            return task['provider'] != 'exa' and original_enqueue(run_id, task)

        monkeypatch.setattr(research, '_enqueue', enqueue)
        providers = {'exa': object(), 'gdelt': SimpleNamespace(search=lambda: None)}
        assert research._confirm_discovered_market_signals(run, countries, providers, set())
        task, = [json.loads(row['payload']) for row in confirmation_tasks(store)]
        assert task['provider'] == 'gdelt'
        assert task['search_scope'] == ['Узбекистан']
        assert task['selected_countries'] == countries
    finally:
        store.close()


def test_confirmation_finishes_current_pages_before_a_second_search(tmp_path, monkeypatch):
    rows = [{'name': 'мука', 'index_inputs': [dict(country='Россия', index=65,
             independent_publishers=1, independent_events=1, activity_sources=[])]}]
    store, research, run = make_service(tmp_path, monkeypatch, rows)
    stamp = datetime.now(timezone.utc).isoformat()
    providers = {'exa': object(), 'gdelt': SimpleNamespace(search=lambda: None)}
    requested = []

    def search(provider, *_args, **_kwargs):
        requested.append(provider)
        return [SearchResult('https://independent.example/statistics',
                             'Продажи муки в России', published_at=stamp)]

    monkeypatch.setattr(research, '_search', search)
    country = ['Россия']
    try:
        assert research._confirm_discovered_market_signals(run, country, providers, set())
        task, = [json.loads(row['payload']) for row in confirmation_tasks(store)]
        research._handle(run, None, task, providers, lambda _: None)
        store.execute("UPDATE job_queue SET status='done' WHERE run_id=? AND task_key LIKE 'search:%'", (run,))

        # A concurrent discovery batch must not spend a confirmation request
        # while the first search already has a suitable page waiting to be read.
        research._confirm_discovered_market_signals(run, country, providers, set())
        queued = store.query("SELECT id,payload FROM job_queue WHERE run_id=? AND status='pending' ORDER BY id", (run,))
        for row in queued:
            payload = json.loads(row['payload'])
            if payload['phase'] == 'market_page':
                result = SearchResult(**payload['result'])
                result.snippet = f'В России за {stamp[:7]} продажи муки выросли на 15%.'
                result.metadata['official_statistics'] = True
                research._market_evidence(result, lambda _: None, screened=True)
                rows[0]['index_inputs'][0]['exact_corroborated'] = True
            else:
                research._handle(run, None, payload, providers, lambda _: None)
            store.execute("UPDATE job_queue SET status='done' WHERE id=?", (row['id'],))

        measured = store.one("SELECT COUNT(*) AS n FROM market_observations WHERE measured=1")['n']
        assert (requested, measured) == (['exa'], 1)
        assert not research._confirm_discovered_market_signals(run, country, providers, set())
    finally:
        store.close()


def test_official_rss_discovery_success_does_not_displace_regional_confirmation(tmp_path, monkeypatch):
    rows = [{'name': 'мука', 'index_inputs': [{
        'country': 'Узбекистан', 'index': 65, 'independent_publishers': 1,
        'independent_events': 1, 'evidence_publishers': ['original.example'],
        'activity_sources': []}]}]
    store, research, run = make_service(tmp_path, monkeypatch, rows)
    try:
        research._market_metrics = {'useful': Counter(rss=4), 'counts': Counter()}
        providers = {'exa': object(), 'rss': SimpleNamespace(search=lambda: None)}
        assert research._confirm_discovered_market_signals(run, ['Узбекистан'], providers, set())
        task, = [json.loads(row['payload']) for row in confirmation_tasks(store)]
        assert task['provider'] == 'exa'
        assert 'sotuv hajmi' in task['query'] and 'Oʻzbekiston' in task['query']
        assert task['exclude_domains'] == ['original.example']
    finally:
        store.close()


def test_confirmation_verifies_relevant_page_without_figures_and_filters_known_publishers(tmp_path, monkeypatch):
    store, research, run = make_service(tmp_path, monkeypatch, [])
    try:
        for provider in ('exa', 'rss'):
            regional = SearchResult(f'https://alternate-{provider}.example/statistics',
                                    'Продажи муки в Беларуси по данным отраслевого союза')
            known = SearchResult('https://www.original.example/ranking', regional.title)
            foreign = SearchResult('https://foreign.example/market',
                                   'Продажи муки в Польше за квартал выросли на 15%')
            off_scope = SearchResult('https://another-market.example/market',
                                     'Продажи муки в России выросли на 15%')
            off_product = SearchResult('https://another-product.example/market',
                                       'Продажи автомобилей в Беларуси выросли на 15%')
            monkeypatch.setattr(research, '_search',
                                lambda *_args, **_kwargs: [known, foreign, off_scope, off_product, regional])
            task = {'phase': 'search', 'provider': provider, 'query': 'Мука продажи Беларусь',
                    'country': 'Беларусь', 'market': True, 'followup': 'confirm_signal',
                    'selected_countries': ['Беларусь'], 'confirmation_product': 'мука',
                    'exclude_domains': ['original.example']}
            research._handle(run, None, task, {provider: object()}, lambda _: None)
        queued = [json.loads(row['payload']) for row in store.query('SELECT payload FROM job_queue ORDER BY id')]
        assert [(item['phase'], item['result']['url']) for item in queued] == [
            ('market_page', 'https://alternate-exa.example/statistics'),
            ('market_page', 'https://alternate-rss.example/statistics')]
    finally:
        store.close()


def test_rss_confirmation_filters_before_applying_the_result_limit(tmp_path, monkeypatch):
    store, research, run = make_service(tmp_path, monkeypatch, [])
    entries = [SearchResult(f'https://original.example/{i}', 'Продажи муки в Беларуси')
               for i in range(12)]
    entries += [SearchResult('https://foreign.example/item', 'Продажи муки в России выросли на 15%'),
                SearchResult('https://unrelated.example/item', 'Продажи холодильников в Беларуси выросли на 15%'),
                SearchResult('https://independent.example/item', 'Продажи муки в Беларуси выросли на 15%')]
    rss = RSSProvider(lambda _url: None, [])
    monkeypatch.setattr(rss, 'discover', lambda *args, **kwargs: entries)
    research._active_kind = 'market'
    research._active_run_id = run
    try:
        found = research._search('rss', rss, 'мука', 'Беларусь', limit=1,
                                 exclude_domains=['original.example'], confirmation_product='мука')
        assert [item.url for item in found] == ['https://independent.example/item']
    finally:
        store.close()
