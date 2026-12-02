import json
from datetime import datetime, timezone
from types import SimpleNamespace

from sales_manager.ai.service import AIService
from sales_manager.ai.service import GigaChatBudgetLimit
from sales_manager.research.market import market_assessment_facts, market_assessment_key, market_ranking
from sales_manager.research.providers import SearchResult
from sales_manager.research.service import ResearchService
from sales_manager.research.normalization import CATEGORIES
from sales_manager.storage import Store
import pytest


def response(rows):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'results': rows})}}]}


@pytest.mark.parametrize('long_urls', [False, True])
def test_market_packets_review_thirty_five_products_and_reuse_cache(tmp_path, monkeypatch, long_urls):
    store = Store(tmp_path / 'packets.sqlite3')
    ai = AIService(store, SimpleNamespace(get=lambda *args: 'test-key'))
    facts = [{'product_id': i, 'source_id': i, 'product': f'товар {i}',
              'excerpt': f'В России растёт спрос на товар серии {i}.', 'metric': 'public_signal'}
             for i in range(1, 36)]
    if long_urls:
        for fact in facts:
            fact['url'] = 'https://news.example/' + 'report' * 300 + '?utm_source=tracking'
    calls = []
    def complete(model, system, prompt, schema, operation):
        payload = json.loads(prompt)
        calls.append(payload)
        assert len(payload) <= 6 and len(prompt) <= 6500
        return response([{'product_id': int(pid), 'direction': 'rising', 'reason': 'Спрос растёт.',
                          'source_ids': [group['facts'][0]['source_id']],
                          'evidence_quote': group['facts'][0]['excerpt']}
                         for pid, group in payload.items()])
    monkeypatch.setattr(ai, '_completion', complete)
    try:
        assert len(ai.review_market(facts + facts)) == 35
        assert {int(pid) for call in calls for pid in call} == set(range(1, 36))
        count = len(calls)
        assert len(ai.review_market(facts)) == 35
        assert len(calls) == count
    finally:
        store.close()


def test_facts_keep_late_candidates_and_declines(tmp_path):
    store = Store(tmp_path / 'wide.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: ''))
    try:
        goods = list(dict.fromkeys(good for names in CATEGORIES.values() for good in names))[:35]
        for i, name in enumerate(goods):
            text = f'В России в октябре 2026 года продажи {name} выросли на 20%.'
            service._market_evidence(SearchResult(f'https://stats.example/{i}', name, text, 'Россия',
                '2026-11-01', {'official_statistics': True, 'product': name}), lambda _: None)
        facts = market_assessment_facts(store, ['Россия'])
        assert len({row['product_id'] for row in facts}) == 35
    finally:
        store.close()


def test_semantic_annotation_and_publisher_count_do_not_set_the_index(tmp_path):
    store = Store(tmp_path / 'rank.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: ''))
    stamp = datetime(2026, 11, 22, tzinfo=timezone.utc)
    try:
        service._market_evidence(SearchResult('https://trade.example/coffee', '',
            'В России за октябрь 2026 года продажи кофе выросли на 32%.',
            'Россия', '2026-11-10', {'official_statistics': True}), lambda _: None)
        for i in range(8):
            service._market_evidence(SearchResult(f'https://publisher{i}.example/report',
                '', f'В России спрос на кофе растёт. Отчёт отраслевого объединения номер {i}.',
                'Россия', '2026-11-20', {'official_statistics': True}), lambda _: None)
        service._market_evidence(SearchResult('https://specialist.example/report', '',
            'В России за октябрь 2026 года продажи промышленных осушителей воздуха выросли на 15%.',
            'Россия', '2026-11-01', {'official_statistics': True}), lambda _: None)
        before = market_ranking(store, ['Россия'], as_of=stamp)
        facts = market_assessment_facts(store, ['Россия'], as_of=stamp)
        fact = next(row for row in facts if row['product'] != 'кофе')
        review = dict(product_id=fact['product_id'], direction='emerging',
                      reason='Появляется спрос на специализированное оборудование.',
                      source_ids=[fact['source_id']], evidence_quote=fact['excerpt'])
        service._put_cache(market_assessment_key(['Россия']), dict(facts=facts, reviews=[review]))
        rows = market_ranking(store, ['Россия'], as_of=stamp)['rows']
        assert [(row['id'], row['demand_percent']) for row in rows] == [
            (row['id'], row['demand_percent']) for row in before['rows']]
        assert next(row for row in rows if row['id'] == fact['product_id'])['trend'] == review
        service._market_evidence(SearchResult('https://specialist.example/decline', '',
            'В России в ноябре 2026 года спрос на промышленные осушители воздуха снизился.',
            'Россия', '2026-11-21', {'official_statistics': True}), lambda _: None)
        facts = market_assessment_facts(store, ['Россия'], as_of=stamp)
        service._put_cache(market_assessment_key(['Россия']), dict(facts=facts, reviews=[review]))
        assert market_ranking(store, ['Россия'], as_of=stamp)['rows'][0]['name'] == 'кофе'
    finally:
        store.close()


def test_market_uses_saved_annotation_without_live_completion(tmp_path, monkeypatch):
    store = Store(tmp_path / 'adaptive.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: 'test-key'))
    ai = service.ai = AIService(store, service.secrets)
    def complete(model, system, prompt, schema, operation):
        payload = json.loads(prompt)
        rows = []
        for pid, group in payload.items():
            fact = group['facts'][0]
            rows.append(dict(product_id=int(pid), direction='stable',
                             reason='Наблюдается спрос.', source_ids=[fact['source_id']],
                             evidence_quote=fact['excerpt']))
        return response(rows)
    monkeypatch.setattr(ai, '_completion', complete)
    try:
        service._market_evidence(SearchResult('https://news.example/coffee', '',
            'В России за октябрь 2026 года продажи кофе выросли на 12%.', 'Россия', '2026-11-01',
            {'official_statistics': True}), lambda _: None)
        original = service.market_ranking(['Россия'])['rows'][0]
        assert ai.review_market(market_assessment_facts(store, ['Россия']))
        def forbidden(*args):
            raise AssertionError('Market activity must never request a metered completion')
        monkeypatch.setattr(ai, '_completion', forbidden)
        service._review_market(['Россия'], lambda _: None)
        row = service.market_ranking(['Россия'])['rows'][0]
        assert row['trend']['direction'] == 'stable'
        assert (row['id'], row['demand_percent']) == (original['id'], original['demand_percent'])
    finally:
        store.close()


def test_optional_market_annotations_have_a_bounded_input(tmp_path):
    store = Store(tmp_path / 'pruning.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: 'test-key'))
    seen = []
    service.ai = SimpleNamespace(review_market=lambda facts: seen.extend({f['product_id'] for f in facts}) or [])
    try:
        products = list(dict.fromkeys(good for goods in CATEGORIES.values() for good in goods))[:35]
        for i, name in enumerate(products):
            text = (f'В России за октябрь 2026 года продажи {name} составили {100 + i} штук.'
                    if i < 10 else f'В России спрос на {name} растёт.')
            service._market_evidence(SearchResult(f'https://news.example/{i}', name, text, 'Россия',
                '2026-11-01', {'official_statistics': True, 'product': name}), lambda _: None)
        service._review_market(['Россия'], lambda _: None)
        assert len(set(seen)) == 6
        assert all(0 <= row['demand_percent'] <= 100 for row in service.market_ranking(['Россия'])['rows'])
    finally:
        store.close()


def test_no_market_generation_when_evidence_has_no_cached_annotation(tmp_path, monkeypatch):
    store = Store(tmp_path / 'budget.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: 'test-key'))
    ai = service.ai = AIService(store, service.secrets)
    def refused(*args):
        raise AssertionError('Unexpected completion for market evidence')
    monkeypatch.setattr(ai, '_completion', refused)
    try:
        service._market_evidence(SearchResult('https://news.example/coffee', '',
            'В России за октябрь 2026 года продажи кофе выросли на 12%.', 'Россия', '2026-11-01',
            {'official_statistics': True}), lambda _: None)
        service._review_market(['Россия'], lambda _: None)
        assert service._cache(market_assessment_key(['Россия'])) is None
        assert len(service.market_ranking(['Россия'])['rows']) == 1
    finally:
        store.close()


@pytest.mark.parametrize('period', ['октябрь 2026 года', '2026 год'])
def test_newer_decline_lowers_index_without_losing_positive_volume(tmp_path, period):
    store = Store(tmp_path / 'declining-leader.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: ''))
    try:
        for name, value in [('кофе', 1000), ('чай', 500)]:
            service._market_evidence(SearchResult(f'https://stats.example/{name}', '',
                f'В России за {period} продажи {name} составили {value} штук.',
                'Россия', '2026-11-01', {'official_statistics': True}), lambda _: None)
        earlier = next(row for row in service.market_ranking(['Россия'])['rows'] if row['name'] == 'кофе')
        service._market_evidence(SearchResult('https://stats.example/decline', '',
            'В России в ноябре 2026 года продажи кофе снизились.',
            'Россия', '2026-11-21', {'official_statistics': True}), lambda _: None)
        coffee = next(row for row in service.market_ranking(['Россия'])['rows'] if row['name'] == 'кофе')
        assert 0 <= coffee['demand_percent'] < earlier['demand_percent']
        assert coffee['measurements'] == earlier['measurements']
        assert coffee['index_inputs'][0]['change'][0]['direction'] < 0
    finally:
        store.close()
