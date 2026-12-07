"""Buyer discovery spends requests only on pages related to the product or buyer role."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sales_manager.research.normalization import buyer_segments, documented_buyer_applications
from sales_manager.research.providers import RSSProvider, SearchResult, buyer_query_relevant, buyer_query_terms
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store

ENTRIES = (
    ('Хлебозавод «Каравай» запустил новую линию', 'Предприятие увеличило выпуск батонов.'),
    ('Mercedes-Benz приостановил производство автомобилей', 'Производство на заводе остановлено.'),
    ('Ритейлер протестирует роботов', 'Продукты будут собирать роботы-манипуляторы.'),
    ('Кондитерская фабрика расширила ассортимент', 'Новые сорта печенья появились в продаже.'),
    ('Оптовый дистрибьютор продуктов открыл склад', 'Компания расширила логистику.'),
)


class Feed(RSSProvider):
    def __init__(self):
        super().__init__(Mock(), [])

    def discover(self, country, limit=None):
        return [SearchResult(f'https://news.example/{index}', title, snippet, country)
                for index, (title, snippet) in enumerate(ENTRIES)]


@pytest.mark.parametrize(('query', 'expected'), [
    ('хлебозавод пекарня', [0]),
    ('кондитерское производство', [3]),
    # Only generic role words: the whole phrase must be present.
    ('оптовый дистрибьютор продуктов', [4]),
])
def test_segment_query_does_not_match_on_a_generic_role_word(query, expected):
    found = Feed().search(query, 'Россия')
    assert [int(item.url.rsplit('/', 1)[1]) for item in found] == expected


def test_query_terms_separate_topic_from_role_words():
    words, distinctive = buyer_query_terms('производитель пищевых продуктов')
    assert len(words) == 3 and distinctive == ['пищев']
    assert buyer_query_relevant('хлебозавод пекарня', 'Пекарня открыла второй цех')
    assert not buyer_query_relevant('кондитерское производство', 'Производство автомобилей сократилось')


def test_search_region_is_context_and_short_product_names_match_whole_words():
    assert not buyer_query_relevant('кондитерское производство Узбекистан',
                                    'Узбекистан выпустил новые автомобили', 'Узбекистан')
    assert not buyer_query_relevant('un Oʻzbekiston', 'Oʻzbekiston universiteti', 'Узбекистан')
    assert buyer_query_relevant('un Oʻzbekiston', 'Un yetkazib berish', 'Узбекистан')


def test_unknown_product_keeps_sales_purchasing_production_and_commercial_use(service):
    tasks = service._company_tasks('полиэфирная сетка', ['Россия'], {'exa': object()})
    queries = [item['query'] for item in tasks if item.get('provider') == 'exa']
    assert all(any(role in query for query in queries)
               for role in ('магазин', 'дистрибьютор', 'закупка', 'переработчик', 'коммерческое применение'))

@pytest.mark.parametrize(('product', 'keywords', 'statement', 'rule'), [
    ('полиэфирная сетка', 'Ключевые слова для поиска компании: продажа; полиэфирная сетка',
     'Закупаем полиэфирную сетку для нашего производства.', 'documented_purchase'),
    ('peliculă antireflex', 'Cuvinte cheie: distribuim peliculă antireflex',
     'Folosim peliculă antireflex.', 'documented_use'),
    ('ceramic fuses', 'Keywords: catalogue ceramic fuses',
     'We sell ceramic fuses.', 'documented_assortment'),
])
def test_keyword_lists_need_independent_commercial_evidence(product, keywords, statement, rule):
    from sales_manager.research.fit_rules import evaluate_fit
    page = {'url': 'https://company.example/', 'source_id': 1, 'text': keywords}
    assert evaluate_fit(product, [page], {}, '')['status'] != 'FIT'
    assert evaluate_fit(product, [dict(page, text=keywords + '\n' + statement)], {}, '')['profile']['rule'] == rule

def test_own_sale_statement_takes_precedence_over_a_matching_sector():
    from sales_manager.research.fit_rules import evaluate_fit

    text = 'Наш магазин стройматериалов работает круглый год.'
    page = {'url': 'https://company.example/', 'source_id': 1, 'text': text}
    assert evaluate_fit('краска', [page], {}, '')['profile']['rule'] == 'activity:construction'
    page['text'] += '\nУ нас можно купить краску, валики и готовые грунтовки.'
    result = evaluate_fit('краска', [page], {}, '')
    assert result['profile']['rule'] == 'documented_assortment'
    assert 'можно купить' in result['reason']


def test_foreign_product_application_requires_an_affirmative_link_to_the_product():
    product = 'peliculă antireflex'
    text = 'Peliculă antireflex este utilizată pentru fabricarea afișajelor industriale.'
    assert list(documented_buyer_applications(product, text))[0][0] == 'fabricarea afișajelor industriale'
    assert buyer_segments(product, evidence=[text], technical_only=True) == ['fabricarea afișajelor industriale']
    assert not list(documented_buyer_applications(product, text.replace('este', 'nu este')))
    assert not buyer_segments(product, evidence=[text.replace('Peliculă antireflex', 'Sticlă optică')],
                              technical_only=True)


@pytest.fixture
def service(tmp_path):
    store = Store(tmp_path / 'precision.sqlite3')
    research = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
    yield research
    store.close()


def run_discovery(service, query, text, *, country='Россия', providers=None, links=True):
    product = service.store.ensure_product('мука')['id']
    run = service.store.execute("INSERT INTO job_runs(kind,product_id,status,created_at,updated_at) "
                                "VALUES('companies',?,'running','2026','2026')", (product,))
    result = SearchResult('https://news.example/story', 'Новость', '', country, metadata={'provider': 'rss'})
    page = {'source_id': service.store.put_source(result.url, 'Новость', text), 'text': text, 'market_text': '',
            'external_links': ['https://advertiser.example/', 'https://partner.example/'] if links else []}
    service._page = Mock(return_value=page)
    task = {'phase': 'discovery', 'url': result.url, 'result': result.to_dict(), 'country': country, 'query': query}
    service._handle(run, product, task, providers or {}, lambda _: None)
    return service.store.query("SELECT payload FROM job_queue WHERE json_extract(payload,'$.phase')='company'")


def test_unrelated_news_article_links_are_not_crawled_as_buyers(service):
    assert not run_discovery(service, 'кондитерское производство',
                             'Mercedes-Benz приостановил производство автомобилей в России.')


def test_relevant_news_article_links_remain_buyer_leads(service):
    assert len(run_discovery(service, 'кондитерское производство',
                             'Кондитерская фабрика закупила оборудование для выпечки.')) == 2


def test_local_news_without_a_product_or_role_does_not_schedule_its_links(service):
    assert not run_discovery(service, 'кондитерское производство Узбекистан',
                             'Узбекистан увеличил производство автомобилей.', country='Узбекистан')


def test_role_news_resolves_a_named_company_without_a_product_mention_or_link(service):
    run_discovery(service, 'хлебозавод пекарня',
                  'ООО «Каравай» открыло пекарню в Ташкенте.', country='Узбекистан',
                  providers={'mediawiki': object()}, links=False)
    tasks = service.store.query('SELECT payload FROM job_queue')
    assert [json.loads(row['payload']).get('entity_name') for row in tasks] == ['Каравай']


def test_article_about_the_product_keeps_its_links(service):
    assert len(run_discovery(service, 'оптовый дистрибьютор продуктов',
                             'Мельница увеличила отгрузки муки хлебозаводам.')) == 2


def test_broad_encyclopedia_page_without_organizations_is_not_queued(service, monkeypatch):
    result = SearchResult('https://ru.wikipedia.org/wiki/Мука', 'Мука',
                          'Мука — продукт питания, получаемый при размоле зерна.', metadata={'provider': 'mediawiki'})
    monkeypatch.setattr(service, '_search', lambda *args, **kwargs: [result])
    task = {'phase': 'search', 'provider': 'mediawiki', 'query': 'мука', 'country': 'Россия'}
    service._handle(1, 1, task, {'mediawiki': object()}, lambda _: None)
    assert service.store.one("SELECT COUNT(*) n FROM job_queue")['n'] == 0


def test_encyclopedia_page_naming_an_organization_remains_a_lead(service, monkeypatch):
    result = SearchResult('https://ru.wikipedia.org/wiki/Хлебозавод', 'Хлебозавод',
                          'ООО «Каравай» управляет хлебозаводом в Москве.',
                          metadata={'provider': 'mediawiki'})
    monkeypatch.setattr(service, '_search', lambda *args, **kwargs: [result])
    task = {'phase': 'search', 'provider': 'mediawiki', 'query': 'мука', 'country': 'Россия'}
    run = service.store.execute("INSERT INTO job_runs(kind,status,created_at,updated_at) "
                                "VALUES('companies','running','2026','2026')")
    service._handle(run, 1, task, {'mediawiki': object()}, lambda _: None)
    assert service.store.one("SELECT COUNT(*) n FROM job_queue")['n'] == 1


def test_encyclopedia_extract_with_a_documented_application_survives_search_screening(service, monkeypatch):
    product = service.store.ensure_product('керамическая мембрана')['id']
    run = service.store.execute("INSERT INTO job_runs(kind,status,created_at,updated_at) "
                                "VALUES('companies','running','2026','2026')")
    result = SearchResult('https://ru.wikipedia.org/wiki/Фильтрация', 'Фильтрация',
                          'Керамическая мембрана используется при очистке промышленных стоков.',
                          metadata={'provider': 'mediawiki'})
    monkeypatch.setattr(service, '_search', lambda *args, **kwargs: [result])
    service._page = Mock(side_effect=AssertionError('Extract already contains the evidence'))
    task = {'phase': 'search', 'provider': 'mediawiki', 'query': 'керамическая мембрана', 'country': 'Россия'}
    service._handle(run, product, task, {'mediawiki': object()}, lambda _: None)
    discovery = json.loads(service.store.one('SELECT payload FROM job_queue WHERE run_id=?', (run,))['payload'])
    service._handle(run, product, discovery, {}, lambda _: None)
    assert discovery['application_hints'][0][0] == 'очистке промышленных стоков'
    service._page.assert_not_called()


def test_documented_application_tries_alternative_source_without_repeating_an_inflection(service):
    product = service.store.ensure_product('керамическая мембрана')['id']
    run = service.store.execute("INSERT INTO job_runs(kind,status,created_at,updated_at) "
                                "VALUES('companies','running','2026','2026')")
    country = 'Россия'
    old_direction = 'очистке промышленных стоков'
    new_direction = 'очистки промышленных стоков'
    quote = 'Керамическая мембрана используется для ' + new_direction
    url = 'https://engineering.example/process'
    source = service.store.put_source(url, text=quote)
    discovery = {'phase': 'discovery', 'country': country, 'url': url, 'source_id': source,
                 'application_hints': [[new_direction, quote]]}
    service.store.execute("INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,'done')",
                          (run, 'application-citation', json.dumps(discovery)))
    service._enqueue(run, {'phase': 'search', 'provider': 'rss', 'country': country, 'query': old_direction,
                           'application': {'direction': old_direction}})

    providers = {'rss': object(), 'mediawiki': object()}
    assert service._buyer_followups(run, product, [country], providers, set())
    assert not service._buyer_followups(run, product, [country], providers, set())
    rows = service.store.query("SELECT payload FROM job_queue WHERE run_id=? "
                               "AND json_extract(payload,'$.phase')='search' ORDER BY id", (run,))
    fallback = json.loads(rows[-1]['payload'])
    assert len(rows) == 2
    assert (fallback['provider'], fallback['query']) == ('mediawiki', 'очистка промышленных стоков')
    assert fallback['application'] == {'direction': new_direction, 'quote': quote, 'source_id': source, 'url': url}


def test_ten_broad_encyclopedia_results_produce_no_discovery_backlog(service, monkeypatch):
    results = [SearchResult(f'https://ru.wikipedia.org/wiki/Статья_{index}', f'Статья {index}',
                            'Общее описание отрасли без названий организаций.',
                            metadata={'provider': 'mediawiki'}) for index in range(10)]
    monkeypatch.setattr(service, '_search', lambda *args, **kwargs: results)
    task = {'phase': 'search', 'provider': 'mediawiki', 'query': 'мука', 'country': 'Россия'}
    service._handle(1, 1, task, {'mediawiki': object()}, lambda _: None)
    assert service.store.one("SELECT COUNT(*) n FROM job_queue")['n'] == 0
