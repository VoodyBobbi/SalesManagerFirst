from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from sales_manager.research.market import extract_observations, market_assessment_facts, market_ranking
from sales_manager.research.providers import GDELTProvider, SearchResult
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store


def test_followup_is_bounded_even_with_full_ranking(tmp_path, monkeypatch):
    store = Store(tmp_path / 'wide.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name: ''))
    goods = ['кофе', 'чай', 'монитор', 'цемент', 'плитка', 'телевизор', 'пылесос', 'розетка',
             'гипсокартон', 'ламинат', 'промышленный осушитель воздуха']
    monkeypatch.setattr('sales_manager.research.service.market_ranking',
                        lambda *args, **kwargs: {'rows': [{'name': name} for name in goods]})
    provider = Mock(search=Mock(return_value=[]))
    monkeypatch.setattr(service, '_providers', lambda: {'firecrawl': provider})
    try:
        run = service.research_market(['Россия'])
        queries = [call.args[0] for call in provider.search.call_args_list]
        assert run['pending'] == 0
        assert any('рост спроса продажи исследование' in query for query in queries)
        assert sum('"промышленный осушитель воздуха"' in query for query in queries) == 1
        assert len(queries) == len(set(queries))
    finally:
        store.close()


def test_recent_comparable_period_wins_and_decline_is_evidence_only(tmp_path):
    store = Store(tmp_path / 'trends.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name: ''))
    stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
    try:
        for year, sales in [(2025, (2000, 1000)), (2026, (1000, 2000))]:
            for product, value in zip(('смартфон', 'ноутбук'), sales):
                service._market_evidence(SearchResult(f'https://stats.example/{year}/{product}', '',
                    f'Продажи товара {product} в России за {year} год составили {value} шт.',
                    'Россия', stamp.isoformat(), {'official_statistics': True}), lambda _: None)
        service._market_evidence(SearchResult('https://news.example/decline', '',
            'Продажи смартфонов в России за ноябрь 2026 года снизились на 10%.',
            'Россия', stamp.isoformat(), {'official_statistics': True}), lambda _: None)
        ranking = market_ranking(store, ['Россия'], as_of=stamp)
        assert [row['name'] for row in ranking['rows']] == ['ноутбук', 'смартфон']
        assert all('2026' in row['basis'] for row in ranking['rows'])
        assert any(fact['metric'] == 'demand_decline' for fact in market_assessment_facts(store, ['Россия'], as_of=stamp))
    finally:
        store.close()


def test_application_evidence_generates_targeted_buyer_queries(tmp_path, monkeypatch):
    store = Store(tmp_path / 'buyers.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name: ''))
    product = store.ensure_product('Детандер')
    provider = Mock()
    provider.search.side_effect = lambda query, *args, **kwargs: ([SearchResult('https://technical.example/about',
        'Детандер', 'Детандер применяется на криогенных заводах.')] if 'назначение отрасли применение' in query else [])
    monkeypatch.setattr(service, '_providers', lambda: {'firecrawl': provider})
    try:
        service.find_companies(product['id'], ['Россия'])
        queries = [call.args[0] for call in provider.search.call_args_list]
        assert 'назначение отрасли применение' in queries[0]
        assert any('криогенный завод закупки' in query for query in queries)
        assert any('оптовый дистрибьютор' in query for query in queries)
    finally:
        store.close()


def test_recovery_uses_deterministic_pipeline_and_gdelt_topics(tmp_path):
    store = Store(tmp_path / 'resume.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name: 'test-key'))
    service.ai = Mock()
    try:
        with service.automatic_recovery():
            assert service._semantic_service('ai.market_review') is None
            assert service._semantic_service('ai.auto_assess') is None
        assert service._semantic_service('ai.market_review') is service.ai
        assert GDELTProvider.topic_for('потребительская электроника и гаджеты спрос новости')
        assert GDELTProvider.topic_for('серверное, сетевое и IT-оборудование спрос новости')
    finally:
        store.close()


def test_public_report_does_not_mix_active_and_baseline_periods():
    text = ('Продажи одежды в России в январе – мае выросли на 17% до 10,8 млрд руб. '
            'Для сравнения: в аналогичный период 2025 г. темп продаж составил 8%.')
    facts = extract_observations('одежда', text, published_at='2026-08-10')
    assert any(fact['value'] == 17 and fact['period'] == '2026-01/2026-05' for fact in facts)
    assert not any(fact['value'] == 17 and fact['period'] == '2025' for fact in facts)


def test_avoided_acquisition_is_not_demand():
    text = 'В России аренда стала заменой покупке, вместо того чтобы тратить средства на приобретение холодильников.'
    assert not extract_observations('холодильник', text, published_at='2026-09-14')
