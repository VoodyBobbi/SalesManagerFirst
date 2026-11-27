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
        for i in range(35):
            name = f'промышленный датчик серии {i}'
            text = f'В России в октябре 2026 года продажи {name} выросли на 20%.'
            service._market_evidence(SearchResult(f'https://stats.example/{i}', name, text, 'Россия',
                '2026-11-01', {'official_statistics': True, 'product': name}), lambda _: None)
        facts = market_assessment_facts(store, ['Россия'])
        assert len({row['product_id'] for row in facts}) == 35
    finally:
        store.close()


def test_grounded_trend_outweighs_publication_volume_but_not_comparable_sales(tmp_path):
    store = Store(tmp_path / 'rank.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: ''))
    stamp = datetime(2026, 11, 22, tzinfo=timezone.utc)
    try:
        for i in range(8):
            service._market_evidence(SearchResult(f'https://publisher{i}.example/report',
                '', f'В России спрос на кофе растёт. Отчёт отраслевого объединения номер {i}.',
                'Россия', '2026-11-20', {'official_statistics': True}), lambda _: None)
        service._market_evidence(SearchResult('https://specialist.example/report', '',
            'В России спрос на промышленные осушители воздуха растёт.',
            'Россия', '2026-11-01', {'official_statistics': True}), lambda _: None)
        facts = market_assessment_facts(store, ['Россия'], as_of=stamp)
        fact = next(row for row in facts if row['product'] != 'кофе')
        review = dict(product_id=fact['product_id'], direction='emerging',
                      reason='Появляется спрос на специализированное оборудование.',
                      source_ids=[fact['source_id']], evidence_quote=fact['excerpt'])
        service._put_cache(market_assessment_key(['Россия']), dict(facts=facts, reviews=[review]))
        rows = market_ranking(store, ['Россия'], as_of=stamp)['rows']
        assert rows[0]['id'] == fact['product_id']
        assert rows[0]['rank_reason']
        service._market_evidence(SearchResult('https://specialist.example/decline', '',
            'В России в ноябре 2026 года спрос на промышленные осушители воздуха снизился.',
            'Россия', '2026-11-21', {'official_statistics': True}), lambda _: None)
        facts = market_assessment_facts(store, ['Россия'], as_of=stamp)
        service._put_cache(market_assessment_key(['Россия']), dict(facts=facts, reviews=[review]))
        assert market_ranking(store, ['Россия'], as_of=stamp)['rows'][0]['name'] == 'кофе'
    finally:
        store.close()


def test_adaptive_review_finds_late_challenger_and_reuses_snapshot(tmp_path, monkeypatch):
    store = Store(tmp_path / 'adaptive.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: 'test-key'))
    ai = service.ai = AIService(store, service.secrets)
    seen, sizes = [], []
    def complete(model, system, prompt, schema, operation):
        payload = json.loads(prompt)
        sizes.append(len(prompt))
        rows = []
        for pid, group in payload.items():
            seen.append(int(pid))
            fact = group['facts'][0]
            rows.append(dict(product_id=int(pid), direction='emerging' if 'серии 34' in group['product'] else 'stable',
                             reason='Наблюдается спрос.', source_ids=[fact['source_id']],
                             evidence_quote=fact['excerpt']))
        return response(rows)
    monkeypatch.setattr(ai, '_completion', complete)
    try:
        for i in range(35):
            name = f'промышленный датчик серии {i}'
            service._market_evidence(SearchResult(f'https://news.example/{i}', name,
                f'В России спрос на {name} растёт.', 'Россия', '2026-11-01',
                {'official_statistics': True, 'product': name}), lambda _: None)
        service._review_market(['Россия'], lambda _: None)
        rows = service.market_ranking(['Россия'])['rows']
        assert rows[0]['name'] == 'промышленный датчик серии 34'
        assert len(set(seen)) == 35
        count = len(sizes)
        service._review_market(['Россия'], lambda _: None)
        assert len(sizes) == count
        assert max(sizes) <= 6500
    finally:
        store.close()


def test_comparable_leaders_prune_candidates_that_cannot_change_rank(tmp_path, monkeypatch):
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
        assert len(set(seen)) == 10
        assert all(row['demand_percent'] is None for row in service.market_ranking(['Россия'])['rows'])
    finally:
        store.close()


def test_budget_failure_can_be_retried_without_changing_facts(tmp_path, monkeypatch):
    store = Store(tmp_path / 'budget.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: 'test-key'))
    ai = service.ai = AIService(store, service.secrets)
    def refused(*args):
        raise GigaChatBudgetLimit('Лимит токенов.')
    monkeypatch.setattr(ai, '_completion', refused)
    try:
        service._market_evidence(SearchResult('https://news.example/coffee', '',
            'В России спрос на кофе растёт.', 'Россия', '2026-11-01',
            {'official_statistics': True}), lambda _: None)
        service._review_market(['Россия'], lambda _: None)
        assert not (service._cache(market_assessment_key(['Россия'])) or {}).get('complete')
        monkeypatch.setattr(ai, '_completion', lambda *args: response([]))
        service._review_market(['Россия'], lambda _: None)
        saved = service._cache(market_assessment_key(['Россия']))
        assert not saved['complete'] and saved['reviewed_ids'] == []

        def accepted(model, system, prompt, schema, operation):
            pid, group = next(iter(json.loads(prompt).items()))
            fact = group['facts'][0]
            return response([dict(product_id=int(pid), reason='Наблюдается спрос.',
                                  direction='unclear', source_ids=[fact['source_id']],
                                  evidence_quote=fact['excerpt'])])
        monkeypatch.setattr(ai, '_completion', accepted)
        service._review_market(['Россия'], lambda _: None)
        assert service._cache(market_assessment_key(['Россия']))['complete']
    finally:
        store.close()


@pytest.mark.parametrize('period', ['октябрь 2026 года', '2026 год'])
def test_newer_decline_demotes_old_volume_leader_without_losing_measurement(tmp_path, period):
    store = Store(tmp_path / 'declining-leader.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *args: ''))
    try:
        for name, value in [('кофе', 1000), ('чай', 500)]:
            service._market_evidence(SearchResult(f'https://stats.example/{name}', '',
                f'В России за {period} продажи {name} составили {value} штук.',
                'Россия', '2026-11-01', {'official_statistics': True}), lambda _: None)
        service._market_evidence(SearchResult('https://stats.example/decline', '',
            'В России в ноябре 2026 года продажи кофе снизились.',
            'Россия', '2026-11-21', {'official_statistics': True}), lambda _: None)
        rows = service.market_ranking(['Россия'])['rows']
        assert [row['name'] for row in rows] == ['чай', 'кофе']
        assert rows[1]['demand_percent'] is None
        assert 'спада' in rows[1]['rank_reason']
    finally:
        store.close()
