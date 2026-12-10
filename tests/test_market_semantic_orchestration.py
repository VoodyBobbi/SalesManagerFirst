from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sales_manager.research.market import extract_observations, market_assessment_facts, market_declines, market_ranking
from sales_manager.research.normalization import market_product_kind
from sales_manager.research.providers import GDELTProvider, RateLimitError, SearchResult, TransientProviderError
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store, now


def test_followup_is_bounded_even_with_full_ranking(tmp_path, monkeypatch):
    store = Store(tmp_path / 'wide.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name: ''))
    goods = ['кофе', 'чай', 'монитор', 'цемент', 'плитка', 'телевизор', 'пылесос', 'розетка',
             'гипсокартон', 'ламинат', 'промышленный осушитель воздуха']
    for offset, good in enumerate(goods):
        service._market_evidence(SearchResult(f'https://publisher.test/market/{offset}', '',
            f'В России вырос спрос на {good}.', published_at=now(),
            metadata={'official_statistics': True, 'product': good}), lambda _: None)
    provider = Mock(search=Mock(return_value=[]))
    monkeypatch.setattr(service, '_providers', lambda: {'firecrawl': provider})
    try:
        run = service.research_market(['Россия'])
        queries = [call.args[0] for call in provider.search.call_args_list]
        assert run['pending'] == 0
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


@pytest.mark.parametrize('application_path', ['application', 'catalog'])
def test_buyer_lookup_keeps_useful_result_after_generic_hit_from_same_site(tmp_path, monkeypatch, application_path):
    from sales_manager.research.extraction import parse_page

    store = Store(tmp_path / 'buyers.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name: ''))
    product = store.ensure_product('Детандер')
    provider = Mock()
    application = 'Детандер применяется на криогенных заводах.'
    companies = {
        'https://cryo.example/': ('ООО Криозавод', 'Мы закупаем детандер для нашего криогенного завода в России.'),
        'https://another.example/': ('ООО Другой завод', 'Наш криогенный завод в России продаёт только компрессоры.'),
    }

    def search(query, *_args, **_kwargs):
        if 'назначение отрасли применение' in query:
            return [SearchResult('https://technical.example/catalog', 'Детандер', 'Детандер и его паспорт.'),
                    SearchResult(f'https://technical.example/{application_path}', 'Детандер', application)]
        if 'криогенный завод закупки' in query:
            return [SearchResult(url, title, text, 'Россия') for url, (title, text) in companies.items()]
        return []

    def fetch(url, country):
        title, text = companies.get(url, ('Назначение', application))
        page = parse_page(f'<title>{title}</title><p>{text}</p>', url, country)
        page['source_id'] = store.put_source(url, page['title'], page['text'])
        return page

    provider.search.side_effect = search
    monkeypatch.setattr(service, '_providers', lambda: {'firecrawl': provider})
    monkeypatch.setattr(service, '_page', fetch)
    try:
        service.find_companies(product['id'], ['Россия'])
        confirmed = store.query("""SELECT c.url FROM companies c JOIN company_fit f ON f.company_id=c.id
            WHERE f.product_id=? AND f.status='FIT'""", (product['id'],))
        assert [row['url'] for row in confirmed] == ['https://cryo.example/'], (
            [call.args[0] for call in provider.search.call_args_list],
            store.query('SELECT c.url,f.status,f.reason FROM companies c JOIN company_fit f ON f.company_id=c.id'))
    finally:
        store.close()


@pytest.mark.parametrize(('product', 'regional'), [
    ('iPhone 15', 'iPhone 15'), ('мука', 'un'), ('неизвестный материал', 'неизвестный материал'),
])
def test_buyer_plan_uses_local_terms_without_replacing_product_specificity(tmp_path, product, regional):
    store = Store(tmp_path / 'buyer-plan.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda name: ''))
    try:
        plans = service._company_tasks(product, ['Узбекистан'], {'exa': object()})
        query, = [task['query'] for task in plans if 'sotib olish' in task.get('query', '')]
        assert query.startswith(f'{regional} sotib olish ')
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


def test_rental_demand_is_not_a_signal_for_either_the_service_or_the_goods():
    text = ('В России спрос на аренду холодильников вырос на 70% за август 2026 года. '
            'В России за август 2026 года было продано 500 холодильников.')
    facts = extract_observations('холодильник', text, published_at='2026-09-14')
    assert [(fact['metric'], fact['value']) for fact in facts] == [('sales', 500)]
    assert not extract_observations('аренда холодильников', text, published_at='2026-09-14')


def test_published_forecast_is_not_an_observed_decline():
    text = 'В России в 2026 году спрос на сталь снизится на 10%.'
    assert list(market_declines('сталь', text, '2026-09-14')) == []


@pytest.mark.parametrize('market,country', [
    ('Казахстане', 'Казахстан'), ('Туркменистане', 'Туркменистан'), ('Узбекистане', 'Узбекистан'),
])
def test_market_name_does_not_supply_a_negation(market, country):
    statement = f'В {market} вырос спрос на холодильники.'
    fact, = extract_observations('холодильник', statement, published_at='2026-11-15')
    assert fact['metric'] == 'public_signal' and fact['country'] == country
    assert list(market_declines('холодильник', statement, '2026-11-15')) == []


def test_consecutive_unrelated_paragraphs_do_not_inherit_market():
    text = 'В Молдове продажи ноутбуков выросли.\nЗа ноябрь 2026 года продали 130 ноутбуков.'
    facts = extract_observations('ноутбук', text, published_at='2026-11-20')
    assert [fact['metric'] for fact in facts] == ['public_signal']


def test_reported_volume_survives_a_decline_in_the_same_sentence():
    statement = 'В Казахстане в ноябре 2026 года продажи ноутбуков снизились на 10% до 500 штук.'
    sales, = extract_observations('ноутбук', statement, published_at='2026-11-23')
    change, = market_declines('ноутбук', statement, '2026-11-23')
    assert (sales['metric'], sales['value'], sales['country']) == ('sales', 500, 'Казахстан')
    assert change['value'] == -10


@pytest.mark.parametrize('raw,kind', [
    ('млн единиц', ''), ('весь тип электрических ламп', 'электрическая лампа'), ('продажа серверов', ''),
    ('оборудование', ''), ('техника', ''), ('устройство', ''), ('г.', ''),
    ('складные смартфоны', 'смартфон'), ('игровой ноутбук', 'ноутбук'),
    ('легковой электромобиль', 'электромобиль'), ('оптический гироскоп', 'оптический гироскоп'),
])
def test_market_name_type_and_group_are_grounded(raw, kind):
    assert market_product_kind(raw) == kind


@pytest.mark.parametrize('error,attempts', [
    (TransientProviderError('Transient handshake failure', retry_after=.01), 2),
    (RateLimitError('Rate limited', retry_after=120), 1),
])
def test_provider_retry_is_bounded_and_does_not_block_other_sources(tmp_path, error, attempts):
    store = Store(tmp_path / 'retries.sqlite3')
    research = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    failing = Mock(search=Mock(side_effect=[error, []]))
    healthy = Mock(search=Mock(return_value=[SearchResult('https://publisher.test/market', '',
        f'В Казахстане за {now()[:7]} продажи кондиционеров выросли на 15%.', published_at=now(),
        metadata={'official_statistics': True})]))
    tasks = [{'phase': 'search', 'provider': name, 'query': 'кондиционеры', 'country': 'Казахстан',
              'market': True, 'selected_countries': ['Казахстан']} for name in ('broken', 'healthy')]
    try:
        result = research._run('market', None, ['Казахстан'], tasks, {'broken': failing, 'healthy': healthy},
                               lambda _: None, None)
        assert failing.search.call_count == attempts
        assert result['count'] == 1 and result['pending'] == 0
        assert result['diagnostic']['useful_providers'] == {'healthy': 1}
        assert result['diagnostic']['rankings'] == 1
    finally:
        store.close()


@pytest.mark.parametrize('fetched_page', [False, True])
def test_same_publication_is_extracted_once_across_market_scopes(tmp_path, monkeypatch, fetched_page):
    store = Store(tmp_path / 'scopes.sqlite3')
    research = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    text = (f'В Казахстане за {now()[:7]} продажи кондиционеров выросли на 15%. '
            f'В Молдове за {now()[:7]} продажи холодильников выросли на 20%.')
    url = 'https://publisher.test/report'
    metadata = {} if fetched_page else {'official_statistics': True}
    search_title = 'Анализ торговли'
    provider = Mock(search=Mock(side_effect=lambda *args, **kwargs: [
        SearchResult(url, search_title, text, published_at=now(), metadata=metadata.copy())]))
    fetch = Mock(return_value=SimpleNamespace(url=url, text=f'<article><h1>Отчёт</h1><p>{text}</p></article>'))
    monkeypatch.setattr(research.fetcher, 'fetch', fetch)
    monkeypatch.setattr(research, '_providers', lambda: {'gdelt': provider})
    monkeypatch.setattr('sales_manager.research.service.CATEGORIES', {'бытовая техника': ['холодильник']})
    try:
        first = research.research_market(['Казахстан'])
        if fetched_page:
            search_title = 'Данные о продажах'
        second = research.research_market(['Молдова'])
        assert [row['name'] for row in first['ranking']['rows']] == ['кондиционер']
        assert [row['name'] for row in second['ranking']['rows']] == ['холодильник']
        assert second['diagnostic']['extraction_cache_hits'] == 1
        assert [row['country'] for row in store.query('SELECT country FROM market_observations ORDER BY id')] == [
            'Казахстан', 'Молдова']
        assert fetch.call_count == int(fetched_page)
    finally:
        store.close()
