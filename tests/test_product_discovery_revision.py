import json
from types import SimpleNamespace

import pytest

from sales_manager.ai.service import AIService
from sales_manager.research.extraction import parse_page
from sales_manager.research.market import extract_observations
from sales_manager.research.normalization import product_candidates, unresolved_product_candidates
from sales_manager.research.providers import SearchResult
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store, now


@pytest.mark.parametrize(('phrase', 'expected'), [
    ('криостаты', 'криостат'), ('оптические гироскопы', 'оптический гироскоп'),
    ('оптические волокна', 'оптическое волокно'),
])
def test_uncommon_goods_in_explicit_market_context(phrase, expected):
    found = product_candidates(f'В России вырос спрос на {phrase}.')
    assert expected in found


@pytest.mark.parametrize('name', ['эффективность', 'мощность', 'технологии', 'услуги компании', 'Сбербанк',
                                 'эту модель', 'данные модели'])
def test_non_goods_remain_excluded(name):
    assert not product_candidates(f'В России вырос спрос на {name}.')


def test_market_evidence_does_not_use_an_unnamed_model_as_a_product():
    text = 'В июле 2026 года в России продажи этой модели выросли на 3,3%.'
    assert not unresolved_product_candidates(text)
    assert not extract_observations('эта модель', text, published_at='2026-08-01')


def test_catalog_cards_and_product_heading_are_structured_candidates():
    html = ('<meta property="og:type" content="product"><h1>Криостат</h1>'
            '<div data-product-name="Оптический гироскоп">Прибор в каталоге</div>')
    names = [item['name'] for item in parse_page(html, 'https://catalog.example')['products']]
    assert set(product_candidates('Каталог.', structured_names=names)) == {'криостат', 'оптический гироскоп'}


@pytest.mark.parametrize('prefix', ['', 'Смартфон упомянут в справке. '])
def test_semantic_name_check_runs_after_collection_and_reuses_cache(tmp_path, monkeypatch, prefix):
    store = Store(tmp_path / 'unknown.sqlite3')
    keys = SimpleNamespace(get=lambda *args: 'test-key')
    research = ResearchService(store, keys)
    ai = research.ai = AIService(store, keys)
    text = prefix + 'В России в октябре 2026 года вырос спрос на флюксорезонаторы.'
    candidates = unresolved_product_candidates(text)
    assert candidates and candidates[0]['name'] == 'флюксорезонаторы'
    calls = []
    def complete(model, system, prompt, schema, operation):
        calls.append(operation)
        evidence = json.loads(prompt)
        rows = [dict(slot=int(slot), is_product=True, kind=item['name'], needs_research=True,
                     evidence_quote=item['context']) for slot, item in evidence.items()]
        return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'results': rows})}}]}
    monkeypatch.setattr(ai, '_completion', complete)
    try:
        run_id = store.execute("INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)",
                               ('market', 'running', '["Россия"]', now(), now()))
        research._active_run_id = run_id
        result = SearchResult('https://news.example/emerging', '', text, 'Россия',
                              '2026-11-01', {'official_statistics': True})
        research._enqueue(run_id, {'phase': 'market_page', 'result': result.to_dict()})
        research._market_evidence(result, lambda _: None)
        assert not store.query('SELECT * FROM products')
        assert not calls
        research._review_unknown_products(ai, ['Россия'], lambda _: None)
        assert store.one('SELECT name FROM products')['name'] == 'флюксорезонаторы'
        assert store.one('SELECT COUNT(*) n FROM market_observations')['n'] == 1
        research._review_unknown_products(ai, ['Россия'], lambda _: None)
        assert calls == ['product_names']
    finally:
        store.close()


def test_redirected_market_pages_keep_source_links_for_semantic_discovery(tmp_path, monkeypatch):
    store = Store(tmp_path / 'redirect.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: 'test-key'))
    text = 'В России в октябре 2026 года вырос спрос на флюксорезонаторы.'
    try:
        run = store.execute("INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)",
                            ('market', 'running', '["Россия"]', now(), now()))
        service._active_run_id = run
        for domain in ['first.example', 'second.example']:
            service._enqueue(run, {'phase': 'market_page', 'result': SearchResult(
                f'https://{domain}/old', published_at='2026-11-01', metadata={'provider': 'rss'}).to_dict()})
        def page(url, country):
            target = url.replace('/old', '/new')
            sid = store.put_source(target, text=text, published_at='2026-11-01')
            return dict(url=target, text=text, market_text=text, source_id=sid, published_at='2026-11-01')
        monkeypatch.setattr(service, '_page', page)
        rows = store.query('SELECT * FROM job_queue WHERE run_id=?', (run,))
        rows = [{**row, '_payload': json.loads(row['payload'])} for row in rows]
        for row in rows:
            assert not service._run_queue_task(run, None, row, {}, lambda _: None, set())
        assert all(json.loads(row['payload'])['result']['metadata']['market_source_id']
                   for row in store.query('SELECT payload FROM job_queue'))
        ai = SimpleNamespace(review_product_names=lambda candidates: [
            {**item, 'kind': item['name']} for item in candidates])
        service._review_unknown_products(ai, ['Россия'], lambda _: None)
        assert store.one('SELECT COUNT(*) n FROM products')['n'] == 1
    finally:
        store.close()
