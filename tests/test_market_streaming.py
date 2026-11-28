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
from sales_manager.research.providers import RSSProvider, SearchResult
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
    signal = 'В Молдове вырос спрос на кофе.'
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
def test_market_persists_distinct_stop_reasons(market, monkeypatch, limit, value, reason):
    store, research = market
    monkeypatch.setattr(module, limit, value)
    feed = RSSProvider(research._document, ['https://test.example/feed'])
    monkeypatch.setattr(research, '_providers', lambda: {'rss': feed})
    monkeypatch.setattr(research.fetcher, 'fetch_document', lambda *_: pytest.fail('budget exhausted'))
    result = research.research_market(['Молдова'])
    assert result['status'] == 'interrupted' and result['pending'] == 1
    assert result['reason'] == reason and result['diagnostic']['reason'] == reason
    assert store.one('SELECT reason FROM job_runs')['reason'] == reason
    assert not store.one("SELECT id FROM job_queue WHERE status='running'")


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


def test_exchange_article_requires_actual_domestic_purchase(market, monkeypatch):
    store, research = market
    stamp = datetime.now(timezone.utc).date().isoformat()
    url = 'https://publisher.test/post/42'
    html = (f'<time itemprop="dateCreated" datetime="{stamp}T00:00:00+00:00"></time>'
            '<article><p>На торгах ГТСБТ предприниматели из Турции приобрели цемент.</p>'
            '<p>На внутреннем рынке местные предприниматели закупили хлопчатобумажную ткань.</p></article>')
    monkeypatch.setattr(research, '_page', lambda *_: parse_market_page(html, url))
    result = SearchResult(url, 'Итоги торгов ГТСБТ', metadata={'provider': 'rss', 'selected_countries': ['Туркменистан']})
    research._market_evidence(result, lambda _: None)
    facts = store.query('SELECT p.name,o.value,o.measured,o.country,o.published_at FROM market_observations o '
                        'JOIN products p ON p.id=o.product_id')
    assert facts == [{'name': 'хлопчатобумажная ткань', 'value': None, 'measured': 0,
                      'country': 'Туркменистан', 'published_at': stamp}]
    assert [row['name'] for row in research.market_ranking(['Туркменистан'])['rows']] == ['хлопчатобумажная ткань']


def test_market_page_uses_the_article_json_ld_date():
    html = ('''<script type="application/ld+json">{"@graph": [
        {"@type": "WebSite", "datePublished": "2021-01-01"},
        {"@type": "NewsArticle", "datePublished": "2026-08-12"}]}</script>'''
            '<article><h1>Рынок кофе</h1><p>В Молдове вырос спрос на кофе.</p></article>')
    page = parse_market_page(html, 'https://publisher.test/article')
    assert page['published_at'] == '2026-08-12'
    assert 'В Молдове вырос спрос на кофе.' in page['market_text']


@pytest.mark.parametrize('interrupt', [False, True])
def test_market_keeps_local_results_during_saved_semantic_review(market, monkeypatch, interrupt):
    store, research = market
    started, released, cancel = threading.Event(), threading.Event(), threading.Event()
    key = SimpleNamespace(get=lambda name, default='': 'fixture' if name == 'gigachat_key' else default)
    research.secrets = key
    stamp = datetime.now(timezone.utc).date().isoformat()
    research._market_evidence(SearchResult('https://publisher.test/article', '', 'В Молдове вырос спрос на кофе.',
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
