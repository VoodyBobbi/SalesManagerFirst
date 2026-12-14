from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import runpy
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from openpyxl import Workbook

from sales_manager.research.safe_http import DnsFetchError, FetchError, FetchResult, SafeFetcher
from sales_manager.research.service import ResearchService
from sales_manager.research.statistics import (
    RETAIL_TABLES, STATISTICS_SOURCES, ContractRegister, ExchangeRegister, RetailIndexReport, PublishedSalesReport,
    _retail_index_rows, exchange_trades, retail_table_facts,
    statistics_candidates, statistics_facts, statistics_snapshot_current,
    TradeWorkbookRegister, trade_workbook_facts, validate_retail_excerpt,
)
from sales_manager.storage import Store


def test_public_statistics_probe_requires_stored_evidence_and_checks_every_result(tmp_path, monkeypatch):
    from sales_manager.research.providers import RSSProvider

    probe = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'packaging/check_public_statistics.py'))
    directories = RSSProvider.STATISTICS_DIRECTORIES
    headquarters = 'https://office.am/'
    publication = headquarters + 'releases/retail-sales.csv'
    page = ('<table><tr><th>Code</th><th>Name</th><th>National Implementing Agency (NIA)</th></tr>'
            f'<tr><td>ARM</td><td>Armenia</td><td><a href="{headquarters}">Statistical Office</a></td></tr></table>')
    html = '<a href="/releases/retail-sales.csv">Dataset of retail sales by product</a>'
    country = 'Армения'
    year = datetime.now(timezone.utc).year - 1
    with closing(Store(tmp_path / 'sources.sqlite3')) as store:
        service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
        def directory(url):
            assert url in directories
            return FetchResult(url, 200, page.encode() if url == directories[0] else b'<table/>', 'text/html')

        def resource(url, portal):
            assert portal == headquarters
            if url == headquarters:
                return FetchResult(url, 200, html.encode(), 'text/html')
            assert url == publication
            csv = f'Product;Country;Year;Sales (units)\ncoffee;AM;{year};182\ncoffee;DE;{year};532'
            return FetchResult(url, 200, csv.encode(), 'text/csv')

        monkeypatch.setattr(service.fetcher, 'fetch_document', directory)
        monkeypatch.setattr(service.fetcher, 'fetch_statistics_resource', resource)
        found, = probe['discovery_checks'](service, [country])
        saved = store.one("SELECT * FROM statistics_snapshots WHERE kind='discovered_table'")
        assert saved['document_url'] == publication and saved['period'] == str(year)
        task = service._market_feed_task(headquarters + 'new-edition.csv', 'statistics_portal', country, [country])
        task.update(statistics_portal=headquarters, statistics_title='Dataset of retail sales by product')
        def offline(*_):
            raise DnsFetchError('DNS')
        monkeypatch.setattr(service, '_read_portal_resource', offline)
        service._market_statistics_portal(1, task, lambda _: None)
        assert store.one("SELECT url FROM sources WHERE text LIKE '%Проверенный снимок из хранилища%'")['url'] == publication
        with pytest.raises(DnsFetchError):
            service._market_statistics_portal(1, {**task, 'statistics_title': 'Other series'}, lambda _: None)
        store.execute('UPDATE statistics_snapshots SET fetched_at=?',
                      ((datetime.now(timezone.utc) - timedelta(days=181)).isoformat(),))
        with pytest.raises(DnsFetchError):
            service._market_statistics_portal(1, task, lambda _: None)
    assert found['status'] == 'pass', found
    assert found['fetched_links'] == [publication]
    evidence, = found['documents'].values()
    assert evidence['products'] == 1 and '182' in evidence['excerpt']
    for other_status, expected in [('pass', 0), ('unavailable', 2), ('incomplete', 2),
                                   ('source_or_format_error', 1), ('no_evidence', 1)]:
        assert probe['exit_code']([found, {'status': other_status}]) == expected


def test_public_statistics_probe_reports_empty_discovery(tmp_path, monkeypatch):
    probe = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'packaging/check_public_statistics.py'))
    with closing(Store(tmp_path / 'sources.sqlite3')) as store:
        service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
        page = ('<table><tr><th>Code</th><th>Name</th><th>National Implementing Agency (NIA)</th></tr>'
                '<tr><td>ARM</td><td>Armenia</td><td><a href="https://office.am/">Statistical Office</a></td></tr></table>')
        monkeypatch.setattr(service.fetcher, 'fetch_document', lambda url: FetchResult(url, 200, page.encode(), 'text/html'))
        monkeypatch.setattr(service.fetcher, 'fetch_statistics_resource',
                            lambda url, portal: FetchResult(url, 200, b'<p>No publication.</p>', 'text/html'))
        result, = probe['discovery_checks'](service, ['Армения'])
    assert result['status'] == 'no_evidence' and result['portals'] == ['https://office.am/']
    assert not result['documents'] and probe['exit_code']([result]) == 1


@pytest.mark.parametrize('iso', ['AM', 'MD', 'BY'])
def test_discovered_sales_verify_geography_and_publisher(iso):
    from sales_manager.research.geography import recognized_countries
    from sales_manager.research.statistics import discovered_table_facts
    country, = recognized_countries([iso])
    url = 'https://data.agency.example/exports/annual.csv'
    source = f'Product;Country;Year;Sales (units)\ncoffee;{iso};2025;193\ncoffee;DE;2025;435'
    facts = discovered_table_facts(source.encode(), url, country, date(2026, 6, 1), media_type='text/csv')
    (product, (fact,)), = facts.items()
    assert fact['country'] == country and fact['value'] == 193
    text = f"Документ статистики · {url}\nПортал статистики · https://agency.example/\n{fact['excerpt']}"
    saved = dict(fact, name=product, url=url, text=text)
    assert validate_retail_excerpt(saved) == fact['excerpt']
    assert not validate_retail_excerpt(dict(saved, value=435))
    assert not validate_retail_excerpt(dict(saved, url='https://unrelated.example/table.csv'))


def test_official_annual_matrix_uses_product_rows_and_unambiguous_scale():
    from sales_manager.research.statistics import discovered_table_facts

    book = Workbook()
    sheet = book.active
    sheet.append(['Retail trade turnover', 'Оборот розничной торговли'])
    sheet.append(['by types of goods', 'по видам товаров'])
    sheet.append(['(million AMD)', '(млн. драмов)'])
    sheet.append(['Items', 'Наименование показателей', 2024, 2025, 2026])
    sheet.append(['fruits', 'Фрукты', 20, 1.234, 99])
    sheet.append(['total', 'Всего', 100, 200, 300])

    def facts(official_publisher):
        stream = BytesIO()
        book.save(stream)
        return discovered_table_facts(
            stream.getvalue(), 'https://office.example/data', 'Армения', date(2026, 12, 12),
            official_publisher=official_publisher,
        )

    try:
        assert not facts(False)
        result = facts(True)
        assert set(result) == {'фрукты'}
        (fact,) = result['фрукты']
        assert (fact['value'], fact['unit'], fact['period']) == (1_234_000, 'AMD', '2025')
        sheet.cell(3, 2).value = '(млрд. драмов)'
        assert not facts(True)
    finally:
        book.close()


def test_annual_indicator_validates_country_unit_period_and_original_cells():
    source = STATISTICS_SOURCES['https://siat.stat.uz/data/2683/?lang=ru']
    text = f'''<h1>{source.title}</h1><dl><dt>Имя индикатора</dt><dd>{source.title}</dd>
        <dt>Периодичность</dt><dd>Годовой</dd><dt>Единица измерения</dt><dd>{source.unit}</dd></dl>
        <table><tr><th>Разрез</th><th>2024</th><th>2025</th></tr>
        <tr><td>Республика Узбекистан</td><td>123,0</td><td>135,3</td></tr></table>'''
    today = date(2026, 12, 4)
    fact, = statistics_facts(text.encode(), source, today)['уголь']
    assert fact['metric'] == 'consumption_growth' and fact['value'] == 10 and fact['period'] == '2025'
    row = dict(fact, name='уголь', url=source.url, text=fact['excerpt'])
    assert validate_retail_excerpt(row) == fact['excerpt']
    assert not validate_retail_excerpt(dict(row, value=9))
    for before, after in [('Республика Узбекистан', 'Ташкентская область'), ('Тысяч тонн', 'Сум'),
                          ('2024', '2023'), ('123,0', '0')]:
        with pytest.raises(FetchError):
            statistics_facts(text.replace(before, after).encode(), source, today)


def _workbook(year, *, heading='Structure of retail trade turnover, by types of goods',
              units='thousand manats'):
    book = Workbook()
    sheet = book.active
    sheet.append([heading])
    sheet.append([units])
    sheet.append(['Goods', year - 1, year, year + 1])
    sheet.append(['Fruits', 12, 23.5, 90])
    sheet.append(['Furniture', 9, 15, 16])
    sheet.append(['Coffee, tea, cocoa and spices', 17, 29, 31])
    sheet.append(['Other food products', 15, 24, 30])
    stream = BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


def test_retail_table_stores_comparable_verified_rows(tmp_path, monkeypatch):
    table = next(table for table in RETAIL_TABLES.values() if table.currency == 'AZN')
    as_of = datetime.now(timezone.utc).date()
    year = as_of.year - 1
    responses = []

    def fetch(url):
        responses.append(url)
        return FetchResult(url, 200, _workbook(year))

    store = Store(tmp_path / 'market.sqlite3')
    try:
        service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
        monkeypatch.setattr(service.fetcher, 'fetch_spreadsheet', fetch)
        countries = [table.country]
        provider = service._providers()['rss']
        task = service._market_feed_task(table.url, 'retail_table', table.country, countries)
        result = service._run('market', None, countries, [task], {'rss': provider}, lambda _message: None, None)
        assert result['count'] == 2
        rows = store.query('SELECT * FROM market_observations ORDER BY value DESC')
        assert [(row['value'], row['unit'], row['period']) for row in rows] == [
            (23500, 'AZN', str(year)), (15000, 'AZN', str(year)),
        ]
        assert [row['name'] for row in service.market_ranking(countries)['rows']] == ['фрукты', 'мебель']
        source = store.one('SELECT url,text FROM sources WHERE id=?', (rows[0]['source_id'],))
        stored = {**source, **rows[0], 'name': 'фрукты'}
        assert validate_retail_excerpt(stored) == stored['excerpt']
        assert not validate_retail_excerpt({**stored, 'value': 90000})
        assert not validate_retail_excerpt({**stored, 'text': ''})
        assert responses == [table.url]
        snapshot = store.one('SELECT * FROM statistics_snapshots WHERE country=?', (table.country,))
        assert (snapshot['kind'], snapshot['period']) == ('retail_table', str(year))
        assert snapshot['document_url'] == table.url
        assert store.one('SELECT COUNT(*) AS n FROM statistics_snapshots WHERE country=?',
                         (table.country,))['n'] == 1
    finally:
        store.close()


def test_current_statistics_snapshot_is_reused_without_duplicate_confirmations(tmp_path, monkeypatch):
    table = next(table for table in RETAIL_TABLES.values() if table.currency == 'AZN')
    as_of = datetime.now(timezone.utc).date()
    year = as_of.year - 1
    with closing(Store(tmp_path / 'market.sqlite3')) as store:
        service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
        monkeypatch.setattr(service.fetcher, 'fetch_spreadsheet',
                            lambda url: FetchResult(url, 200, _workbook(year)))
        countries = [table.country]
        provider = service._providers()['rss']
        task = service._market_feed_task(table.url, 'retail_table', table.country, countries)
        service._run('market', None, countries, [task], {'rss': provider}, lambda _message: None, None)
        assert store.one('SELECT COUNT(*) AS n FROM market_observations')['n'] == 2

        store.execute("DELETE FROM cache WHERE key LIKE 'retail-table:v1:%'")

        def fail(url):
            raise DnsFetchError('Временная ошибка DNS')

        monkeypatch.setattr(service.fetcher, 'fetch_spreadsheet', fail)
        task = service._market_feed_task(table.url, 'retail_table', table.country, countries)
        service._run('market', None, countries, [task], {'rss': provider}, lambda _message: None, None)
        # The same verified rows are reused, so confirmations are not inflated.
        assert store.one('SELECT COUNT(*) AS n FROM market_observations')['n'] == 2
        assert store.one("SELECT COUNT(*) AS n FROM sources WHERE title LIKE 'Исторический снимок%'")['n'] == 1
        # A fallback stays out of the cache and is retried from the publisher.
        assert store.one("SELECT COUNT(*) AS n FROM cache WHERE key LIKE 'retail-table:v1:%'")['n'] == 0


@pytest.mark.parametrize('heading,units', [
    ('Consumer price indices by types of goods', 'thousand manats'),
    ('Structure of retail trade turnover, by types of goods', 'percent of total'),
])
def test_retail_table_rejects_incompatible_measurements(heading, units):
    table = next(table for table in RETAIL_TABLES.values() if table.currency == 'AZN')
    with pytest.raises(FetchError, match='нет подтверждённых продаж'):
        retail_table_facts(_workbook(2025, heading=heading, units=units), table, date(2026, 11, 28))


def test_retail_pdf_uses_previous_year_index_with_unchanged_scope():
    report = next(source for source in STATISTICS_SOURCES.values() if isinstance(source, RetailIndexReport))
    context = f'{report.heading}\n{report.scope}\nв сопоставимых ценах; год к году'
    page = '2023    2024    2025\nСахар    101,2    110    122,4\nМука    120    103    97,5'
    facts = dict(_retail_index_rows(report, report.pages[0], context, page, date(2026, 11, 28)))
    assert [(item['metric'], item['value']) for item in facts.values()] == [
        ('sales_growth', 22.4), ('demand_decline', -2.5),
    ]
    for product, item in facts.items():
        stored = {**item, 'name': product, 'url': report.url, 'text': item['excerpt']}
        assert validate_retail_excerpt(stored)
        assert not validate_retail_excerpt({**stored, 'period': '2024'})
    assert not list(_retail_index_rows(report, report.pages[0], context.replace('год к году', 'доля'),
                                      page, date(2026, 11, 28)))


def test_periodic_statistics_uses_downloaded_snapshot_after_dns_failure(tmp_path, monkeypatch):
    import sales_manager.research.service as orchestration

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 29, tzinfo=tz)

    report = next(source for source in STATISTICS_SOURCES.values() if isinstance(source, RetailIndexReport))
    document = 'https://www.stat.tj/wp-content/uploads/2026/10/retail-2026.pdf'
    context = f'{report.heading}\n{report.scope}\nв сопоставимых ценах; год к году'
    page = '2023    2024    2025\nСахар    101,2    110    122,4'
    extracted = {name: [fact] for name, fact in
                 _retail_index_rows(report, report.pages[0], context, page, date(2026, 11, 29))}
    monkeypatch.setattr(orchestration, 'datetime', Clock)
    with closing(Store(tmp_path / 'research.sqlite3')) as store:
        service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
        assert store.one('SELECT * FROM statistics_snapshots') is None
        store.save_statistics_snapshot(source_key=report.url, country=report.country, kind='retail_index',
                                       document_url=document, title=report.title, period='2025',
                                       facts=extracted, provenance='Проверенный снимок из хранилища · 2025')
        assert service._statistics_snapshot(report, date(2026, 11, 29)) is None
        urls = []

        def fail(url):
            urls.append(url)
            raise DnsFetchError('Временная ошибка DNS')

        monkeypatch.setattr(service.fetcher, 'fetch_document', lambda url: FetchResult(
            url, 200, f'<a href="{document}">Основные показатели торговли и услуг 2026</a>'.encode()))
        countries = [report.country]
        provider = service._providers()['rss']
        task = service._market_feed_task(report.url, 'retail_table', report.country, countries)
        monkeypatch.setattr(service.fetcher, 'fetch_statistics_pdf', lambda url: FetchResult(url, 200, b'%PDF'))
        monkeypatch.setattr(orchestration, 'statistics_facts', lambda *args, **kwargs: extracted)
        service._run('market', None, countries, [task], {'rss': provider}, lambda _message: None, None)

        store.execute("DELETE FROM cache WHERE key LIKE 'periodic-statistics:%'")
        monkeypatch.setattr(service.fetcher, 'fetch_statistics_pdf', fail)
        service._run('market', None, countries, [task], {'rss': provider}, lambda _message: None, None)
        assert urls == [document]
        stored = store.one('SELECT * FROM statistics_snapshots')
        assert stored['period'] == '2025' and stored['document_url'] == document
        assert store.one('SELECT COUNT(*) AS n FROM market_observations')['n'] == len(extracted)
        source = store.one("SELECT url,title,text FROM sources WHERE title LIKE 'Исторический снимок%'")
        assert source['url'] == document
        assert 'Проверенный снимок из хранилища · 2025' in source['text']
        assert service._statistics_snapshot(report, date(2026, 11, 29)) is not None
        assert service._statistics_snapshot(report, date(2027, 1, 1)) is None
        assert not statistics_snapshot_current('retail_index', '2025', date(2027, 1, 1))
        # A fallback must be retried from the publisher, not frozen in the cache.
        assert store.one("SELECT COUNT(*) AS n FROM cache WHERE key LIKE 'periodic-statistics:%'")['n'] == 0


def test_statistics_reserve_does_not_substitute_another_source_of_same_kind(tmp_path):
    first = 'https://siat.stat.uz/data/2683/?lang=ru'
    second = 'https://siat.stat.uz/data/3729/?lang=ru'
    with closing(Store(tmp_path / 'statistics.sqlite3')) as store:
        store.save_statistics_snapshot(source_key=first, country='Узбекистан', kind='annual_indicator',
                                       document_url=first, title='Показатель', period='2025', facts={},
                                       provenance=f'Документ статистики · {first}')
        assert store.latest_statistics_snapshot('Узбекистан', 'annual_indicator', first) is not None
        assert store.latest_statistics_snapshot('Узбекистан', 'annual_indicator', second) is None


def test_exchange_stores_reconciled_domestic_turnover_over_complete_sessions(tmp_path, monkeypatch):
    from sales_manager.research.statistics import exchange_market_date

    source = next(source for source in STATISTICS_SOURCES.values() if isinstance(source, ExchangeRegister))
    today = exchange_market_date(datetime.now(timezone.utc))
    sessions = [(today, 90), (today - timedelta(days=1), 80),
                (today - timedelta(days=2), 75), (today - timedelta(days=3), 70)]
    downloads = []

    def fetch(url):
        downloads.append(url)
        if url == source.sessions_url:
            return [dict(id=identity, type='trading', title=day.strftime('%d.%m.%Y')) for day, identity in sessions]
        session = int(parse_qs(urlsplit(url).query)['group'][0])
        assert session != 90
        if session == 75:
            return [{'invalid': True}]
        rows = [dict(id=session * 100 + index, subgroup_id=9, group_id=session, type='internal',
                     buyer_country=source.country, seller_country=source.country, currency='TMT',
                     title=title, amount=2, price=total / 2, total=total)
                for index, (title, total) in enumerate([('Полипропилен', session), ('Габардин ткань', 20),
                                                       ('Линт хлопковый (с условием экспорта)', 1000)])]
        return [dict(id=9, tradings=rows, deals_count='Заключено сделок - 2',
                     total_sum=f'Итого сумма - {sum(row["total"] for row in rows)}'),
                dict(id=10, tradings=[], deals_count='Всего заключено сделок - 2')]

    with closing(Store(tmp_path / 'research.sqlite3')) as store:
        service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
        monkeypatch.setattr(service.fetcher, 'fetch_public_json', fetch)
        countries = [source.country]
        provider = service._providers()['rss']
        monkeypatch.setattr(provider, 'market_expansion_inputs', lambda _countries: [])
        # This test verifies exchange reconciliation. Additional demand
        # confirmation is covered separately and must not fetch live RSS.
        monkeypatch.setattr(provider, 'search', lambda *args, **kwargs: [])
        task = service._market_feed_task(source.url, 'retail_table', source.country, countries)
        result = service._run('market', None, countries, [task], {'rss': provider}, lambda _message: None, None)
        assert result['count'] == 2
        assert len(downloads) == 4
        rows = store.query('''SELECT p.name,o.value,o.unit,o.period FROM market_observations o
                              JOIN products p ON p.id=o.product_id ORDER BY o.value DESC''')
        assert [(r['name'], r['value'], r['unit'], r['period']) for r in rows] == [
            ('полипропилен', 150, 'TMT', f'{sessions[-1][0]}/{sessions[1][0]}'),
            ('габардин', 40, 'TMT', f'{sessions[-1][0]}/{sessions[1][0]}'),
        ]
        payload = fetch(downloads[-1])
        payload[0]['tradings'].pop()
        with pytest.raises(FetchError, match='неполный раздел'):
            exchange_trades(payload, source, sessions[-1][1])


def test_exchange_workbook_counts_distinct_contract_references_in_completed_dates():
    source = next(source for source in STATISTICS_SOURCES.values() if isinstance(source, TradeWorkbookRegister))
    as_of = date(2026, 11, 29)

    def row(day, number, title, *, deal=0, market=source.market, execution=''):
        return day.strftime('%d/%m/%Y') + ' 00:00:00', deal, '3500.0000', number, title, 5, 'тонна', market, execution

    book = Workbook()
    book.active.append(source.columns)
    last = as_of - timedelta(days=1)
    earlier = last - timedelta(days=1)
    book.active.append(row(as_of, 1, 'Цемент'))
    book.active.append(row(last, 10, 'Пшеница', deal=100))
    book.active.append(row(last, 10, 'Пшеница', deal=101))
    book.active.append(row(last, 20, 'Цемент', market='экспортный'))
    book.active.append(row(last, 30, 'Цемент'))
    book.active.append(row(last, 30, 'Пшеница'))
    book.active.append(row(last, 40, 'Цемент', execution='Расторгнут'))
    book.active.append(row(earlier, 10, 'Пшеница'))
    book.active.append(row(earlier, 11, 'Пшеница'))
    book.active.append(row(earlier, 21, 'Портландцемент ПЦ II'))
    book.active.append(row(earlier - timedelta(days=1), 22, 'Цемент'))
    stream = BytesIO()
    book.save(stream)
    book.close()
    facts = trade_workbook_facts(lambda _: stream.getvalue(), source, as_of, lambda: None)
    assert {name: item[0]['value'] for name, item in facts.items()} == {'пшеница': 2, 'цемент': 1}
    for name, (item,) in facts.items():
        data = {**item, 'name': name, 'url': source.url, 'text': item['excerpt']}
        assert item['period'] == f'{earlier}/{last}'
        assert validate_retail_excerpt(data) == item['excerpt']
        assert not validate_retail_excerpt({**data, 'value': 10})


def test_public_sales_table_keeps_sample_period_and_separate_card_counts():
    report = next(source for source in STATISTICS_SOURCES.values() if isinstance(source, PublishedSalesReport))
    table = report.tables[0]
    headers = ''.join(f'<th>{label}</th>' for label in table.heading)
    html = f'''<p>{report.date_clause}</p><table><tr>{headers}</tr>
        <tr><td>Подсолнечное масло, 1 л</td><td>1 250</td><td>800</td></tr>
        <tr><td>Подсолнечное масло, 2 л</td><td>1 500</td><td>600</td></tr>
        <tr><td>Разные товары</td><td>10000</td><td>400</td></tr></table>'''.encode()
    facts = statistics_facts(html, report, date(2026, 11, 28))
    assert list(facts) == ['растительное масло']
    for value, item in zip((1250, 1500), facts['растительное масло'], strict=True):
        stored = {**item, 'name': 'растительное масло', 'url': report.url, 'text': item['excerpt']}
        assert item['value'] == value and item['period'] == f'P30D/{report.sample_date}'
        assert validate_retail_excerpt(stored)
        assert not validate_retail_excerpt({**stored, 'value': 800})


def test_next_uzum_publication_validates_new_url_and_sample_date():
    report = next(source for source in STATISTICS_SOURCES.values() if isinstance(source, PublishedSalesReport))
    today = date(2027, 11, 28)
    document = report.url + 'novoe-issledovanie/'
    catalog = f'''<a href="https://another.example/novoe-issledovanie/">Аналитика Uzum Market</a>
        <a href="{document}">Продажи и спрос на Uzum Market</a>'''
    assert statistics_candidates(report, catalog, today) == [(document, None)]
    headers = ''.join(f'<th>{label}</th>' for label in report.tables[0].heading)
    article = f'''<p>7 ноября 2027 года мы собрали данные SellerPro.</p><table>
        <tr>{headers}</tr><tr><td>Подсолнечное масло</td><td>50</td><td>40</td></tr></table>'''
    fact, = statistics_facts(article.encode(), report, today)['растительное масло']
    assert fact['period'] == 'P30D/2027-11-07'
    row = {**fact, 'name': 'растительное масло', 'url': document,
           'text': f"Документ статистики · {document}\nДата отбора · 2027-11-07\n{fact['excerpt']}"}
    assert validate_retail_excerpt(row) == fact['excerpt']
    with pytest.raises(FetchError):
        statistics_facts(article.replace('2027', '2028').encode(), report, today)


def test_contract_register_counts_distinct_signed_goods_and_retains_the_evidence(tmp_path, monkeypatch):
    report = next(source for source in STATISTICS_SOURCES.values() if isinstance(source, ContractRegister))
    book = Workbook()
    sheet = book.active
    sheet.append(report.columns)
    stamp = datetime.now(timezone.utc)

    def add(number, subject, code, status=report.signed_status, price=100):
        sheet.append([status, number, stamp.date(), 'Buyer', 'Supplier', price, 'proc', '', '', '',
                      subject, code, ''])

    add('1', 'Mobilier de birou', '39100000-3')
    add('1', 'Mobilier de birou', '39100000-3')
    add('2', 'Anvelope de vară', '34300000-0')
    add('3', 'Anvelope de iarnă și baterii', '34300000-0')
    add('4', 'Servicii de reparație mobilier', '39100000-3')
    add('5', 'Mobilier de birou', '39100000-3', 'Acord adițional de majorare')
    add('6', 'Mobilier de birou', '39100000-3')
    add('6', '', '', 'Acord adițional de rezoluțiune', 0)
    add('7', 'Mobilier de birou', '39100000-3', price=0)
    add('8', 'Mobilier', '39100000-3')
    add('8', 'Televizoare', '32300000-6')
    stream = BytesIO()
    book.save(stream)
    book.close()
    facts = statistics_facts(stream.getvalue(), report, stamp.date())
    assert set(facts) == {'мебель', 'шина'}
    for name, (fact,) in facts.items():
        assert (fact['country'], fact['metric'], fact['unit'], fact['value']) == ('Молдова', 'purchases', 'contracts', 1)
        item = {**fact, 'name': name, 'url': report.url, 'text': fact['excerpt']}
        assert validate_retail_excerpt(item)
        assert not validate_retail_excerpt({**item, 'value': 2})
    store = Store(tmp_path / 'contracts.sqlite3')
    try:
        service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
        download = report.url + f'/resource/12345678-0000-0000-0000-123456789abc/download/contracte-{stamp.year}.xlsx'

        def fetch(url, *, max_bytes):
            assert max_bytes == report.max_bytes
            assert url == download
            return FetchResult(url, 200, stream.getvalue())

        monkeypatch.setattr(service.fetcher, 'fetch_document', lambda url: FetchResult(
            url, 200, f'<a href="{download}">Contracte {stamp.year}</a>'.encode()))
        monkeypatch.setattr(service.fetcher, 'fetch_spreadsheet', fetch)
        countries = [report.country]
        task = service._market_feed_task(report.url, 'retail_table', report.country, countries)
        result = service._run('market', None, countries, [task], {'rss': service._providers()['rss']}, lambda _: None, None)
        assert result['count'] == 2 and result['pending'] == 0
        rows = result['ranking']['rows']
        assert {row['name'] for row in rows} == {'мебель', 'шина'}
        assert all(row['measurements'][0]['unit'] == 'contracts' for row in rows)
    finally:
        store.close()


def test_spreadsheet_redirect_encodes_official_filename_and_rejects_other_origin(monkeypatch):
    fetcher = SafeFetcher()
    requests = []
    origin = 'https://stat.example'
    location = '/Продажи товаров.xls'.encode('utf-8').decode('latin-1')

    def request(url, _limit, *, timeout):
        requests.append(url)
        if url.endswith('/table'):
            return 302, {'location': location}, b''
        return 200, {'content-type': 'application/vnd.ms-excel'}, b'workbook'

    monkeypatch.setattr(fetcher, '_check_robots', lambda _url: None)
    monkeypatch.setattr(fetcher, '_request', request)
    result = fetcher.fetch_spreadsheet(origin + '/table')
    assert result.url == requests[-1] and '%20' in result.url and '%D0' in result.url
    location = 'https://another.example/file.xls'
    with pytest.raises(FetchError, match='перенаправлена'):
        fetcher.fetch_spreadsheet(origin + '/table')
    assert len(requests) == 3
