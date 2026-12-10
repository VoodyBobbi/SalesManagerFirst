import json
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest

from sales_manager.ai.service import AIService
from sales_manager.research import service as module
from sales_manager.research.extraction import parse_market_page
from sales_manager.research.providers import ProviderError, RSSProvider, RateLimitError, SearchResult, TransientProviderError
from sales_manager.research.safe_http import TransientFetchError
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store, now


@pytest.fixture
def market(tmp_path):
    store = Store(tmp_path / 'market.sqlite3')
    keys = SimpleNamespace(get=lambda name, default='': default)
    yield store, ResearchService(store, keys)
    store.close()


def feed_document(url, items, *, body=''):
    date = datetime.now(timezone.utc).isoformat()
    xml = ''.join(f'<item><link>{escape(link)}</link><title>{escape(title)}</title><pubDate>{date}</pubDate>'
                  f'<content:encoded><![CDATA[{body}]]></content:encoded></item>' for link, title in items)
    return {'url': url, 'text': '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>'
            + xml + '</channel></rss>'}


def test_published_body_is_processed_while_an_independent_feed_waits(market, monkeypatch):
    store, research = market
    slow, fast = 'https://slow.test/feed', 'https://fast.test/feed'
    article = 'https://fast.test/story'
    signal = f'В Молдове за {now()[:7]} продажи кофе выросли на 15%.'
    confirmed = threading.Event()

    def document(url):
        if url == slow:
            assert confirmed.wait(4), 'an independent publisher held up confirmed evidence'
            return feed_document(url, [])
        return feed_document(url, [(article, 'Рынок кофе')], body=f'<p>{signal}</p>')

    def emit(_message):
        if store.one('SELECT id FROM market_observations'):
            confirmed.set()

    monkeypatch.setattr(research, '_providers', lambda: {'rss': RSSProvider(document, [slow, fast])})
    monkeypatch.setattr(research, '_page', lambda *_: pytest.fail('complete syndicated article was fetched again'))
    result = research.research_market(['Молдова'], emit)
    assert confirmed.is_set()
    assert result['count'] == 1 and result['pending'] == 0 and result['rss_remaining'] == 0
    assert result['diagnostic']['pages_checked'] == 1
    assert result['diagnostic']['evidence_publishers'] == ['fast.test']


def test_market_filters_before_page_work_and_finishes_all_custom_feeds(market, monkeypatch):
    store, research = market
    urls = [f'https://publisher.test/feed/{i}' for i in range(19)]
    checked, fetched = [], []
    cancel = threading.Event()

    def document(url):
        fetched.append(url)
        selected = [(f'https://publisher.test/{i}', 'В Молдове вырос спрос на кофе.') for i in range(56)]
        noise = [(f'https://publisher.test/noise/{i}', 'Расписание футбольных матчей') for i in range(300)]
        return feed_document(url, selected + noise if url == urls[0] else noise[:1])

    def article(result, _emit):
        checked.append(result.url)
        if len(checked) == 3:
            cancel.set()

    monkeypatch.setattr(research, '_providers', lambda: {'rss': RSSProvider(document, urls)})
    monkeypatch.setattr(research, '_market_evidence', article)
    first = research.research_market(['Молдова'], cancel=cancel)
    assert first['reason'] == 'user' and first['rss_remaining'] > 0
    assert not store.one("SELECT id FROM job_queue WHERE json_extract(payload,'$.rss_remaining') IS NOT NULL")
    page_jobs = store.one("SELECT COUNT(*) n FROM job_queue WHERE json_extract(payload,'$.phase')='market_page'")['n']
    assert page_jobs <= module.RSS_PAGE_BATCH + module.MARKET_SOURCE_WORKERS * module.MARKET_FEED_BATCH
    with pytest.raises(ValueError, match='Сохранённое исследование'):
        research.resume_market(first['run_id'], ['Молдова'])
    checked.clear()
    fetched.clear()
    second = research.research_market(['Молдова'])
    assert second['status'] == 'complete' and second['pending'] == 0
    assert len(fetched) == len(urls) and set(fetched) == set(urls)
    assert len(checked) == len(set(checked)) == 56
    assert second['diagnostic']['entries_seen'] == 374


@pytest.mark.parametrize(('limit', 'value', 'reason'), [
    ('MARKET_PASS_SECONDS', 0, 'time_limit'),
    ('MARKET_PASS_REQUESTS', 0, 'request_limit'),
])
def test_market_persists_distinct_discovery_limits(market, monkeypatch, limit, value, reason):
    store, research = market
    monkeypatch.setattr(module, limit, value)
    feed = RSSProvider(research._document, ['https://test.example/feed'])
    monkeypatch.setattr(research, '_providers', lambda: {'rss': feed})
    monkeypatch.setattr(research.fetcher, 'fetch_document', lambda *_: pytest.fail('budget exhausted'))
    result = research.research_market(['Молдова'])
    assert result['status'] == 'paused' and result['pending'] == 0 and result['deferred'] == 1
    assert result['reason'] == 'discovery_limited' and result['diagnostic']['discovery_limit'] == reason
    assert store.one('SELECT reason FROM job_runs')['reason'] == 'discovery_limited'
    assert not store.one("SELECT id FROM job_queue WHERE status='running'")


def test_full_market_rating_is_available_while_discovery_queue_is_saved(market, monkeypatch):
    store, research = market
    monkeypatch.setattr(module, 'MARKET_PASS_REQUESTS', 0)
    feed = RSSProvider(research._document, ['https://test.example/feed'])
    monkeypatch.setattr(research, '_providers', lambda: {'rss': feed})
    monkeypatch.setattr(module, 'market_ranking', lambda *args, **kwargs: {
        'rows': [{'id': number, 'index_inputs': []} for number in range(10)]})
    result = research.research_market(['Молдова'])
    assert result['status'] == 'complete_partial' and result['reason'] == 'discovery_limited'
    assert result['deferred'] == 1 and len(result['ranking']['rows']) == 10
    assert result['message'].startswith('Результаты доступны. Найдено товаров: 10.')
    assert 'продолжатся в фоне' not in result['message']
    assert store.one('SELECT status FROM job_queue')['status'] == 'deferred'


def test_existing_rss_queue_is_screened_and_resumed(market, monkeypatch):
    store, research = market
    countries = ['Молдова']
    run_id = store.execute('INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)',
                           ('market', 'interrupted', json.dumps(countries, ensure_ascii=False), now(), now()))
    url = 'https://publisher.test/article'
    stamp = datetime.now(timezone.utc).date().isoformat()
    relevant = SearchResult(url, 'В Молдове вырос спрос на кофе.', published_at=stamp).to_dict()
    irrelevant = SearchResult('https://publisher.test/noise', 'Расписание футбольных матчей', published_at=stamp).to_dict()
    research._enqueue(run_id, {'phase': 'search', 'provider': 'rss', 'market': True, 'discover': True,
        'query': '*:market-v3', 'country': 'Молдова', 'selected_countries': countries,
        'rss_remaining': [irrelevant, relevant]})
    feed = RSSProvider(lambda url: feed_document(url, []), ['https://publisher.test/feed'])
    monkeypatch.setattr(research, '_providers', lambda: {'rss': feed})
    visited = []
    monkeypatch.setattr(research, '_market_evidence', lambda result, emit: visited.append(result.url))
    result = research.resume_market(run_id, countries)
    assert result['run_id'] == run_id and result['pending'] == result['rss_remaining'] == 0
    assert visited == [url]


def test_saved_rss_confirmation_is_resumed_after_time_limit(market, monkeypatch):
    store, research = market
    countries = ['Молдова']
    run_id = store.execute("""INSERT INTO job_runs(kind,status,reason,countries,created_at,updated_at)
        VALUES('market','paused','discovery_limited',?,?,?)""",
        (json.dumps(countries, ensure_ascii=False), now(), now()))
    task = dict(phase='search', provider='rss', query='кофе', country=countries[0], market=True,
                selected_countries=countries, confirmation_product='кофе', followup='confirm_signal',
                deferred_reason='time_limit')
    research._enqueue(run_id, task)
    store.execute("UPDATE job_queue SET status='deferred' WHERE run_id=?", (run_id,))
    feed = RSSProvider(lambda url: feed_document(url, []), ['https://publisher.test/feed'])
    report = SearchResult('https://independent.test/report', 'В Молдове вырос спрос на кофе.', published_at=now())
    monkeypatch.setattr(research, '_providers', lambda: {'rss': feed})
    monkeypatch.setattr(feed, 'discover', lambda *args, **kwargs: [report])
    visited = []
    monkeypatch.setattr(research, '_market_evidence', lambda result, emit: visited.append(result.url))

    result = research.resume_market(run_id, countries)

    assert result['run_id'] == run_id and result['status'] == 'complete'
    assert result['diagnostic']['confirmation_pages_checked'] == 1
    assert visited == [report.url]


def test_market_reads_bounded_reserve_after_strong_publications(market, monkeypatch):
    _, research = market
    countries = ['Молдова']
    stamp = now()
    publisher = 'https://publisher.test'
    hidden, strong, spare, excess, outdated = [f'{publisher}/{page}' for page in (
        'hidden', 'strong', 'spare', 'excess', 'outdated')]
    coffee = f'В Молдове за {stamp[:7]} продажи кофе выросли на 15%.'
    appliances = f'В Молдове за {stamp[:7]} продажи холодильников выросли на 20%.'
    hits = [SearchResult(hidden, 'Итоги месяца', 'Вышел новый отчёт.'),
            SearchResult(strong, 'Рынок холодильников', appliances, published_at=stamp),
            SearchResult(spare, 'Программа мероприятий'),
            SearchResult(excess, 'Программа следующей недели'),
            SearchResult(outdated, 'Итоги месяца', published_at='2020-01-01')]
    bodies = {hidden: coffee, strong: appliances, spare: 'Объявлена программа праздника.'}
    visited = []

    def page(url, _country):
        visited.append(url)
        return {'url': url, 'title': 'Опубликованные данные', 'market_text': bodies[url], 'published_at': stamp}

    monkeypatch.setattr(research, '_search', lambda *_args, **_kwargs: hits)
    monkeypatch.setattr(research, '_page', page)
    monkeypatch.setattr(module, 'CATEGORIES', {})
    tasks = [{'phase': 'search', 'provider': 'exa', 'query': 'спрос Молдова', 'country': countries[0],
              'market': True, 'selected_countries': countries}]
    result = research._run('market', None, countries, tasks, {'exa': object()}, lambda _: None, None)

    assert visited == [strong, hidden, spare]
    assert {row['name'] for row in result['ranking']['rows']} == {'кофе', 'холодильник'}
    assert result['diagnostic']['reserve_pages_admitted'] == 2
    assert result['pending'] == 0


def test_market_drain_continues_after_discovery_budget(market, monkeypatch):
    store, research = market
    monkeypatch.setattr(module, 'MARKET_PASS_REQUESTS', 1)
    inspected = []
    countries = ['Молдова']
    tasks = [{'phase': 'search', 'provider': 'fixture', 'query': query, 'country': countries[0],
              'market': True, 'selected_countries': countries} for query in ('first', 'second')]

    def handle(run_id, _product, task, *_):
        if task['phase'] == 'search':
            if task['query'] == 'second':
                inspected.append('second')
                return
            research._take_request()
            research._enqueue(run_id, {'phase': 'market_page',
                                       'result': SearchResult('https://publisher.test/story').to_dict()})
        else:
            research._take_request()
            inspected.append(task['result']['url'])

    monkeypatch.setattr(research, '_handle', handle)
    result = research._run('market', None, countries, tasks, {'fixture': object()}, lambda _: None, None)
    assert result['status'] == 'paused' and result['pending'] == 0
    assert result['diagnostic']['discovery_limit'] == 'request_limit'
    assert inspected == ['https://publisher.test/story']
    assert store.one('SELECT status FROM job_queue WHERE json_extract(payload,"$.query")=?', ('second',))['status'] == 'deferred'
    resumed = research._run('market', None, countries, tasks, {'fixture': object()}, lambda _: None, None)
    assert resumed['run_id'] == result['run_id'] and resumed['status'] == 'complete'
    assert inspected == ['https://publisher.test/story', 'second']


def test_market_cooling_pages_do_not_starve_discovery(market, monkeypatch):
    store, research = market
    monkeypatch.setattr(module, 'RSS_PAGE_BATCH', 2)
    countries = ['Молдова']
    tasks = [{'phase': 'search', 'provider': 'fixture', 'query': query, 'country': countries[0],
              'market': True, 'selected_countries': countries} for query in ('cooled', 'healthy')]
    healthy = []

    def handle(run_id, _product, task, *_):
        if task['phase'] == 'search':
            for i in range(4 if task['query'] == 'cooled' else 1):
                url = f'https://{task["query"]}.test/{i}'
                research._enqueue(run_id, {'phase': 'market_page', 'result': SearchResult(url).to_dict()})
        elif 'cooled.test' in task['result']['url']:
            raise TransientFetchError('Temporary publisher rate limit', 120)
        else:
            healthy.append(task['result']['url'])

    monkeypatch.setattr(research, '_handle', handle)
    result = research._run('market', None, countries, tasks, {'fixture': object()}, lambda _: None, None)
    assert result['status'] == 'complete' and result['pending'] == 0
    assert result['reason'] == 'source_cooldown_exhausted'
    assert healthy == ['https://healthy.test/0']
    assert store.one("SELECT COUNT(*) n FROM job_queue WHERE status='deferred'")['n'] == 4


def test_invalid_query_does_not_disable_other_queries_to_the_same_adapter(market, monkeypatch):
    store, research = market
    countries = ['Молдова']
    tasks = [{'phase': 'search', 'provider': 'fixture', 'query': query, 'country': countries[0],
              'market': True, 'selected_countries': countries} for query in ('invalid', 'valid')]
    inspected = []

    def handle(_run_id, _product, task, *_):
        inspected.append(task['query'])
        if task['query'] == 'invalid':
            raise ProviderError('The adapter rejected this query')

    monkeypatch.setattr(research, '_handle', handle)
    result = research._run('market', None, countries, tasks, {'fixture': object()}, lambda _: None, None)
    assert inspected == ['invalid', 'valid'] and result['pending'] == 0
    assert store.one('SELECT status FROM job_queue WHERE json_extract(payload,"$.query")=?', ('invalid',))['status'] == 'failed'


def test_adapter_resumes_after_cooldown_while_other_work_is_active(market, monkeypatch):
    store, research = market
    monkeypatch.setattr(module, 'MARKET_RETRY_GRACE', .005)
    countries = ['Молдова']
    tasks = [{'phase': 'search', 'provider': name, 'query': name, 'country': countries[0],
              'market': True, 'selected_countries': countries} for name in ('cooling', 'healthy')]
    attempts = []
    retried = threading.Event()

    def handle(_run_id, _product, task, *_):
        if task['provider'] == 'healthy':
            assert retried.wait(2)
        else:
            attempts.append(task['query'])
            if len(attempts) == 1:
                raise RateLimitError('Temporary adapter limit', retry_after=.02)
            retried.set()

    monkeypatch.setattr(research, '_handle', handle)
    result = research._run('market', None, countries, tasks,
                           {name: object() for name in ('cooling', 'healthy')}, lambda _: None, None)
    assert attempts == ['cooling', 'cooling'] and result['pending'] == result['deferred'] == 0
    assert store.query("SELECT DISTINCT status FROM job_queue") == [{'status': 'done'}]


def test_repeated_adapter_failures_defer_only_its_lane(market, monkeypatch):
    store, research = market
    countries = ['Молдова']
    tasks = [{'phase': 'search', 'provider': provider, 'query': str(index),
              'country': countries[0], 'selected_countries': countries}
             for provider in ('unavailable', 'healthy') for index in range(6)]
    visits = []

    def handle(_run, _product, task, *_):
        visits.append((task['provider'], task['query']))
        if task['provider'] == 'unavailable':
            raise TransientProviderError('The source timed out', retry_after=.001)

    monkeypatch.setattr(research, '_handle', handle)
    result = research._run('market', None, countries, tasks,
                           {'unavailable': object(), 'healthy': object()}, lambda _: None, None)
    assert sum(provider == 'unavailable' for provider, _ in visits) == module.MARKET_ADAPTER_FAILURES
    assert sum(provider == 'healthy' for provider, _ in visits) == 6
    assert result['pending'] == 0 and result['deferred'] > 0
    assert result['diagnostic']['adapter_backoffs'] == 1
    assert not store.one("""SELECT id FROM job_queue WHERE status='done'
        AND json_extract(payload,'$.provider')='unavailable'""")


def test_saved_backoff_keeps_market_tasks_for_later_without_retiring_them(market, monkeypatch):
    store, research = market
    countries = ['Молдова']
    signature = json.dumps(countries, ensure_ascii=False)
    run = store.execute("""INSERT INTO job_runs(kind,status,countries,created_at,updated_at)
        VALUES('market','paused',?,?,?)""", (signature, now(), now()))
    start = time.time()
    cooled = {'phase': 'search', 'provider': 'unavailable', 'query': 'paused', 'country': countries[0]}
    research._enqueue(run, {**cooled, 'query': 'previous-failure', 'adapter_attempted_at': start,
                            'adapter_failure_streak': module.ADAPTER_MAX_FAILURES, 'lane_ready_at': start + 300})
    store.execute("UPDATE job_queue SET status='failed' WHERE run_id=?", (run,))
    research._enqueue(run, cooled)
    research._enqueue(run, {**cooled, 'provider': 'healthy', 'query': 'alternative'})
    visits = []
    monkeypatch.setattr(research, '_handle', lambda _run, _product, task, *_: visits.append(task['query']))
    research._run('market', None, countries, [], {'unavailable': object(), 'healthy': object()},
                  lambda _: None, None, run_id=run)
    assert visits == ['alternative']
    assert store.one("""SELECT status FROM job_queue WHERE run_id=? AND
        json_extract(payload,'$.query')='paused'""", (run,))['status'] == 'deferred'


def test_full_region_does_not_suppress_followups_for_another_market(market, monkeypatch):
    store, research = market
    countries = ['Россия', 'Молдова']
    run_id = store.execute('INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)',
                           ('market', 'running', json.dumps(countries, ensure_ascii=False), now(), now()))
    goods = ['ноутбук', 'смартфон', 'планшет', 'монитор', 'принтер', 'телевизор',
             'кофе', 'стиральная машина', 'холодильник', 'кондиционер']
    monkeypatch.setattr(module, 'CATEGORIES', {'электроника': goods})
    for name in goods:
        research._market_evidence(SearchResult(f'https://publisher.test/market/{name}', '',
            f'В России за {now()[:7]} продажи товара «{name}» выросли на 15%.',
            published_at=now(), metadata={'official_statistics': True, 'product': name}), lambda _: None)
    assert research._market_followups(run_id, countries, {'tavily': object(), 'gdelt': object()}, set())
    tasks = [json.loads(row['payload']) for row in store.query('SELECT payload FROM job_queue')]
    assert any(task['provider'] == 'tavily' for task in tasks)
    assert all('Молдова' in task['query'] and 'Россия' not in task['query']
               for task in tasks if task['provider'] == 'tavily')
    assert all(task['search_scope'] == ['Молдова'] for task in tasks if task['provider'] == 'gdelt')
    assert not research._market_followups(run_id, countries, {'tavily': object(), 'gdelt': object()}, set())


def test_combined_top_ten_does_not_replace_higher_scores_for_country_coverage(market, monkeypatch):
    from sales_manager.research import market as market_module

    store, _research = market
    stamp = datetime.now(timezone.utc)
    countries = ['Россия', 'Беларусь', 'Молдова']
    names = ('кофе', 'ноутбук', 'телевизор', 'монитор', 'смартфон', 'холодильник',
             'планшет', 'принтер', 'стиральная машина', 'кондиционер', 'книга', 'мебель')
    facts = [
        dict(product_id=index, observation_id=index, name=name, source_id=index, value=change,
             unit='percent', metric='sales_growth', event_key=str(index), published_at=stamp.isoformat(),
             period=stamp.strftime('%Y-%m'), country=country, url='https://publisher.test/market',
             excerpt=f'Продажи выросли на {change}%')
        for country, goods, change in zip(countries, (names[:10], names[10:11], names[11:]), (45, 10, 15), strict=True)
        for index, name in enumerate(goods, names.index(goods[0]) + 1)
    ]
    for fact in facts:
        fact['measured'] = True
    monkeypatch.setattr(market_module, '_accepted_facts', lambda _, selected, __: [
        fact for fact in facts if fact['country'] in selected
    ])
    alone = market_module.market_ranking(store, countries[:1], as_of=stamp)['rows']
    together = market_module.market_ranking(store, countries, as_of=stamp)['rows']
    assert len(alone) == len(together) == 10
    assert [row['name'] for row in together] == [row['name'] for row in alone]
    assert [row['demand_percent'] for row in together] == [row['demand_percent'] for row in alone]
    assert {row['confidence'] for row in alone} == {'средняя'}
    assert {row['confidence'] for row in together} == {'ограниченная'}
    assert all(row['country_coverage'] == pytest.approx(1 / 3) for row in together)
    assert {market['country'] for row in together for market in row['index_inputs']} == {countries[0]}


def test_next_market_search_retries_previously_deferred_publication(market, monkeypatch):
    store, research = market
    countries = ['Молдова']
    for state in ('interrupted', 'complete'):
        previous = store.execute('INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)',
                                 ('market', state, json.dumps(countries, ensure_ascii=False), now(), now()))
    url = 'https://publisher.test/retry'
    research._enqueue(previous, {'phase': 'market_page', 'result': SearchResult(url).to_dict(),
                                 'outcome': 'deferred', 'ready_at': time.time() - 1, 'failures': 2})
    store.execute("UPDATE job_queue SET status='deferred' WHERE run_id=?", (previous,))
    visits = []
    monkeypatch.setattr(research, '_handle', lambda _run, _product, task, *_: visits.append(task['result']['url']))
    result = research._run('market', None, countries, [], {}, lambda _: None, None)
    assert result['run_id'] == previous and visits == [url]
    assert result['status'] == 'complete' and result['deferred'] == 0
    assert result['diagnostic']['retries_executed'] == 1


def test_exchange_article_requires_actual_domestic_purchase(market, monkeypatch):
    store, research = market
    stamp = datetime.now(timezone.utc).date().isoformat()
    url = 'https://publisher.test/post/42'
    html = (f'<time itemprop="dateCreated" datetime="{stamp}T00:00:00+00:00"></time>'
            '<article><p>На торгах ГТСБТ предприниматели из Турции приобрели цемент.</p>'
            '<p>На внутреннем рынке местные предприниматели\r\n'
            'закупили хлопчатобумажную ткань у поставщика из Туркменистана.</p></article>')
    monkeypatch.setattr(research, '_page', lambda *_: parse_market_page(html, url))
    result = SearchResult(url, 'Итоги торгов ГТСБТ', metadata={'provider': 'rss', 'selected_countries': ['Туркменистан']})
    research._market_evidence(result, lambda _: None)
    facts = store.query('SELECT p.name,o.value,o.measured,o.country,o.published_at FROM market_observations o '
                        'JOIN products p ON p.id=o.product_id')
    assert facts == [{'name': 'хлопчатобумажная ткань', 'value': None, 'measured': 0,
                      'country': 'Туркменистан', 'published_at': stamp}]
    ranking = research.market_ranking(['Туркменистан'])
    assert not ranking['rows']
    assert [row['name'] for row in ranking['unscored_groups']] == ['хлопчатобумажная ткань']


def test_market_page_uses_the_article_json_ld_date():
    html = ('''<script type="application/ld+json">{"@graph": [
        {"@type": "WebSite", "datePublished": "2021-01-01"},
        {"@type": "NewsArticle", "datePublished": "2026-08-12"}]}</script>'''
            '<article><h1>Рынок кофе</h1><p>В Молдове вырос спрос на кофе.</p></article>')
    page = parse_market_page(html, 'https://publisher.test/article')
    assert page['published_at'] == '2026-08-12'
    assert 'В Молдове вырос спрос на кофе.' in page['market_text']


def test_market_list_uses_dated_buyer_scope_and_keeps_individual_goods():
    from sales_manager.research.market import extract_observations, reported_list_products

    page = parse_market_page(
        '<article><h1>Что белорусы чаще всего заказывали в 2025 году</h1>'
        '<p>Список самых популярных товаров в 2025 году возглавляют:</p>'
        '<ul><li>книги</li><li>платья</li></ul></article>', 'https://publisher.test/report')
    assert reported_list_products(page['text']) == {'книга', 'платье'}
    for product in ('книга', 'платье'):
        facts = extract_observations(product, page['text'], published_at='2026-01-15', title=page['title'])
        assert len(facts) == 1
        assert (facts[0]['country'], facts[0]['metric'], facts[0]['value'], facts[0]['period']) == (
            'Беларусь', 'public_signal', None, '2025',
        )
        assert not extract_observations(product, page['text'], published_at='2026-01-15',
                                        title='Где купить эти товары в 2025 году')


def test_purchase_report_follows_only_its_explicit_program_beneficiaries():
    from sales_manager.research.market import extract_observations

    text = ('The vouchers were used by households in the Republic of Moldova.\n'
            'Thus, beneficiary families purchased 27 refrigerators.\n'
            'The suppliers purchased several washing machines.')
    facts = extract_observations('холодильник', text, published_at='2026-04-27')
    assert len(facts) == 1 and facts[0]['country'] == 'Молдова'
    assert not extract_observations('стиральная машина', text, published_at='2026-04-27')


def test_report_series_associates_each_product_and_stops_at_export():
    from sales_manager.research.market import reported_sales_growth

    text = ('Данные торговой сети за январь–сентябрь 2026 года показывают динамику продаж в Армении.\n'
            'Особенно заметный рост показали кухонные комбайны, продажи которых увеличились на 61%. '
            'Среди других товаров оказались микроволновые печи с ростом на 45%.\n'
            'Экспортные продажи холодильников выросли на 18%.\n'
            'Продажи принтеров выросли на 24%.')
    facts = reported_sales_growth(text, '2026-10-04')
    assert [(name, item['value'], item['period'], item['country']) for name, item in facts] == [
        ('кухонный комбайн', 61, '2026-01/2026-09', 'Армения'),
        ('микроволновая печь', 45, '2026-01/2026-09', 'Армения'),
    ]


def test_marketplace_series_requires_a_dated_market_and_keeps_product_changes_separate():
    from sales_manager.research.market import extract_observations, measurement_basis, reported_sales_growth

    text = ('В Казахстане в этом году выросли покупки. С 1 июня по 14 августа жители заказывали одежду. '
            'Аналитики Ozon сравнили продажи этого лета с аналогичным периодом прошлого года.\n'
            'Сезонные товары\n'
            'Постельное белье покупали в 2,5 раза чаще, чем годом ранее. '
            'Продажи свитшотов увеличились на 35%, браслетов — на 20%. '
            'Просмотры телефонов выросли на 200%, холодильников — на 90%. '
            'Миски и салатники покупали в 2 раза чаще.\n'
            'Продажи в России выросли на 100%.\n'
            'Продажи принтеров увеличились на 70%.')
    facts = reported_sales_growth(text, '2026-08-20')
    assert [(name, item['value'], item['period'], item['country']) for name, item in facts] == [
        ('постельное белье', 150, '2026-06-01/2026-08-14', 'Казахстан'),
        ('свитшот', 35, '2026-06-01/2026-08-14', 'Казахстан'),
        ('браслет', 20, '2026-06-01/2026-08-14', 'Казахстан'),
    ]
    assert not reported_sales_growth(text, '')
    assert not reported_sales_growth(text, '2026-06-15')
    extracted = extract_observations('браслет', text, published_at='2026-08-20')
    assert any(item['value'] == 20 and 'выборка маркетплейса' in measurement_basis(item) for item in extracted)


@pytest.mark.parametrize('interrupt', [False, True])
def test_market_keeps_local_results_during_saved_semantic_review(market, monkeypatch, interrupt):
    store, research = market
    started, released, cancel = threading.Event(), threading.Event(), threading.Event()
    key = SimpleNamespace(get=lambda name, default='': 'fixture' if name == 'gigachat_key' else default)
    research.secrets = key
    stamp = datetime.now(timezone.utc).date().isoformat()
    research._market_evidence(SearchResult('https://publisher.test/article', '',
        f'В Молдове за {stamp[:7]} продажи кофе выросли на 15%.',
        published_at=stamp, metadata={'official_statistics': True}), lambda _: None)

    def answer(request):
        if request.url.path.endswith('/oauth'):
            return httpx.Response(200, json={'access_token': 'fixture', 'expires_at': time.time() + 3600})
        started.set()
        if interrupt:
            if not released.wait(5):
                raise AssertionError('test transport was not released')
            return httpx.Response(503)
        body = json.loads(request.content)
        evidence = json.loads(body['messages'][-1]['content'])
        [(product_id, group)] = evidence.items()
        fact = group['facts'][0]
        review = {'product_id': int(product_id), 'direction': 'rising', 'reason': 'Источник сообщает о росте спроса.',
                  'source_ids': [fact['source_id']], 'evidence_quote': fact['excerpt']}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps({'results': [review]})}}],
                                        'usage': {'prompt_tokens': 240, 'completion_tokens': 100}})

    client = httpx.Client(transport=httpx.MockTransport(answer))
    research.ai = AIService(store, key, client=client)
    if not interrupt:
        from sales_manager.research.market import market_assessment_facts
        research.ai.review_market(market_assessment_facts(store, ['Молдова']))
        started.clear()
    def use_saved(facts):
        started.set()
        if interrupt:
            assert cancel.wait(2)
            research._check_cancelled()
        return read_cache(facts)
    read_cache = research.ai.review_market
    monkeypatch.setattr(research.ai, 'review_market', use_saved)
    feed = RSSProvider(lambda url: feed_document(url, []), ['https://publisher.test/feed'])
    monkeypatch.setattr(research, '_providers', lambda: {'rss': feed})
    result = []
    failures = []

    def run():
        try:
            result.append(research.research_market(['Молдова'], cancel=cancel))
        except Exception as error:
            failures.append(error)
        finally:
            store.close()

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert started.wait(4)
        if interrupt:
            cancel.set()
        worker.join(2)
        assert not worker.is_alive() and not failures
        assert result[0]['count'] == 1
        if interrupt:
            assert result[0]['reason'] == 'user'
            assert store.token_usage() == 0
        else:
            assert result[0]['status'] == 'complete'
            assert research.market_ranking(['Молдова'])['rows'][0]['trend']['direction'] == 'rising'
            assert store.token_usage() == 340
            assert result[0]['diagnostic']['ai_tokens'] == 0
    finally:
        cancel.set()
        released.set()
        worker.join(5)
        client.close()
