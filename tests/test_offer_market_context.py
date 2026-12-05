from datetime import datetime, timezone
from types import SimpleNamespace

from sales_manager.research.providers import SearchResult
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store


def test_offer_market_context_collects_product_evidence_before_ai(tmp_path, monkeypatch):
    store = Store(tmp_path / 'offer-market-context.sqlite3')
    service = ResearchService(store, {})
    product = store.ensure_product('кофе')
    stamp = datetime.now(timezone.utc).date().isoformat()
    result = SearchResult('https://market.example/coffee', 'Спрос на кофе вырос',
                          'Спрос на кофе вырос на 12 процентов в России.', 'Россия', stamp,
                          {'provider': 'rss'})
    page_text = ('Спрос на кофе вырос на 12 процентов в России. '
                 'Покупатели чаще выбирают кофе в зернах для офисов.')
    monkeypatch.setattr(service, '_providers', lambda: {'rss': object()})
    monkeypatch.setattr(service, '_search', lambda *args, **kwargs: [result])
    monkeypatch.setattr(service, '_page', lambda *args: {
        'url': result.url, 'title': result.title, 'text': page_text,
        'market_text': page_text, 'published_at': stamp})
    monkeypatch.setattr(service, '_market_candidate', lambda _result: False)
    try:
        context = service._refresh_offer_market_context(product['id'], 'кофе', 'Россия')
        assert len(context) == 1
        assert context[0]['source_id']
        assert 'Спрос на кофе' in context[0]['excerpt']
        source = store.one('SELECT url,text,published_at FROM sources WHERE id=?', (context[0]['source_id'],))
        assert source['url'] == result.url
        assert 'кофе' in source['text']
        cached = store.one("SELECT value FROM cache WHERE key LIKE 'offer-market-context:v1:%'")
        assert cached and context[0]['source_id'] in [row['source_id'] for row in __import__('json').loads(cached['value'])]
    finally:
        store.close()


def test_provider_http_is_interrupted_when_research_is_cancelled(tmp_path, monkeypatch):
    import threading
    import time
    import sales_manager.research.service as module
    from sales_manager.research.providers import ProviderError
    from sales_manager.research.service import Paused

    store = Store(tmp_path / 'cancel-provider.sqlite3')
    service = ResearchService(store, {})
    cancel = threading.Event()
    started = threading.Event()
    interrupted = threading.Event()
    outcome = []

    def blocked_request(*_args, **_kwargs):
        started.set()
        if not interrupted.wait(2):
            raise AssertionError('Cancellation did not interrupt the provider request')
        raise ProviderError('connection closed')

    monkeypatch.setattr(module, 'json_http', blocked_request)
    monkeypatch.setattr(module, 'cancel_provider_http', interrupted.set)
    service._cancel = cancel

    def run():
        try:
            service._json('GET', 'https://api.tavily.com/search', params={'q': 'кофе'})
        except Exception as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run)
    try:
        thread.start()
        assert started.wait(1)
        cancel.set()
        thread.join(1.5)
        assert not thread.is_alive()
        assert interrupted.is_set()
        assert len(outcome) == 1 and isinstance(outcome[0], Paused)
    finally:
        cancel.set()
        thread.join(1)
        store.close()
