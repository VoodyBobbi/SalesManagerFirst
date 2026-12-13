from sales_manager.research.public_sources import (source_urls, public_source_host,
                                                   navigation_links, select_navigation)


def test_directory_retains_members_beyond_first_thirty_and_skips_news_categories():
    from sales_manager.research.public_sources import published_company_sites
    directory = 'https://association.example/members'
    sites = [f'https://member-{number}.example/' for number in range(45)]
    html = ''.join(f'<a href="{site}">Member</a>' for site in sites)
    html += '<a href="/news/category/general">News</a>'
    assert published_company_sites(html, directory) == sites
    assert navigation_links(html, directory, query='industrial supplies') == []


def test_catalogs_and_procurement_are_available_without_manual_urls():
    from sales_manager.research.geography import DEFAULT_COUNTRIES
    assert all(source_urls(name, [country]) for country in DEFAULT_COUNTRIES
               for name in ('catalog', 'procurement'))
    assert source_urls('catalog', ['Россия']) == ['https://gisp.gov.ru/goods/']
    assert source_urls('procurement', ['Кыргызстан']) == ['https://zakupki.gov.kg/popp/?lang=ru']
    assert not source_urls('catalog', ['неизвестная страна'])
    assert not source_urls('procurement', ['Германия'])
    assert source_urls('procurement', ['Кыргызстан', 'Россия']) == [
        'https://zakupki.gov.kg/popp/?lang=ru', 'https://zakupki.gov.ru/']


def test_legacy_hints_are_retained_without_duplicates_or_credentials():
    url = 'https://gisp.gov.ru/goods/'
    assert source_urls('catalog', ['Россия'], [url, url, 'https://user:pass@example.org/']) == [url]
    assert source_urls('catalog', ['Россия'], ['https://catalog.example/'])[0] == 'https://catalog.example/'


def test_portals_are_identified_without_subdomain_spoofing():
    assert public_source_host('https://gisp.gov.ru/company-catalog/123')
    assert public_source_host('https://www.gisp.gov.ru/company-catalog/123')
    assert not public_source_host('https://gisp.gov.ru.example.com/catalog')
    assert not public_source_host('https://gisp.gov.ru@example.com/catalog')


def test_discovery_does_not_follow_accounts_downloads_or_external_sites():
    root = 'https://gisp.gov.ru/goods/'
    html = '''<a href="/goods/flour#section">Мука — каталог</a>
        <a href="/goods/steel">Металлопрокат — каталог</a>
        <a href="/goods/flour">Мука</a>
        <a href="/catalog/login">Каталог вход</a>
        <a href="/catalog?token=abc">Каталог</a>
        <a href="/catalog/archive.zip">Каталог</a>
        <a href="https://other.example/catalog">Каталог</a>
        <a href="http://gisp.gov.ru/catalog">Каталог</a>
        <a href="https://gisp.gov.ru:8443/catalog">Каталог</a>
        <a href="https://user@gisp.gov.ru/catalog">Каталог</a>
        <a href="javascript:alert(0)">Каталог</a>
        <a href="#main">Каталог</a>'''
    links = navigation_links(html, root)
    assert [item['url'] for item in links] == ['https://gisp.gov.ru/goods/flour', 'https://gisp.gov.ru/goods/steel']
    assert len(navigation_links(html, root, limit=1)) == 1
    assert navigation_links(html, root, limit=0) == []
    assert select_navigation(list(reversed(links)), 'мука', limit=1) == links[:1]


def test_navigation_budget_is_bounded_and_unknown_query_explores():
    root = 'https://gisp.gov.ru/goods/'
    html = ''.join(f'<a href="/catalog/{i}">Каталог {i}</a>' for i in range(100))
    assert len(navigation_links(html, root)) == 40
    assert len(select_navigation(navigation_links(html, root), 'unknown product', limit=5)) == 5


def test_catalog_ranks_product_sections_before_applying_the_page_budget():
    root = 'https://directory.example/'
    html = ''.join(f'<a href="/catalog/{i}">Каталог {i}</a>' for i in range(60))
    html += '<a href="/rubrics/4">Мука пшеничная</a>'
    assert navigation_links(html, root, limit=1, query='мука')[0]['url'].endswith('/rubrics/4')

def test_product_listing_retains_company_records_instead_of_more_rubrics():
    root = 'https://directory.example/rubrics/4'
    html = ''.join(f'<a href="/rubrics/{i}">Фильтры и комплектующие {i}</a>' for i in range(10, 80))
    html += '<a href="/company/34">ООО «Дельта»</a><a href="/organization/36">SRL Aurora</a>'
    assert navigation_links(html, root, limit=1, query='фильтры')[0]['url'].endswith('/rubrics/10')
    links = navigation_links(html, root, limit=2, query='фильтры', prefer_records=True)
    assert [item['url'] for item in links] == [
        'https://directory.example/company/34', 'https://directory.example/organization/36']


def test_configured_portal_is_discoverable_but_not_lookalike():
    roots = ['https://directory.example/companies']
    assert public_source_host('https://directory.example/companies/1', roots)
    assert not public_source_host('https://directory.example.other.example/companies/1', roots)
    assert navigation_links('<a href="/list/1">Unternehmen</a>', roots[0]) == [
        {'url': 'https://directory.example/list/1', 'label': 'Unternehmen'}]


def test_statistics_portal_prefers_product_measurements_to_navigation_and_guides():
    from sales_manager.research.public_sources import statistics_links
    root = 'https://portal.example.org/'
    html = '''<html lang="en"><link type="application/atom+xml" href="/export" title="Product sales"/>
        <a href="/ru/">Русский</a><a href="/rss/">Statistics bulletin</a>
        <a href="/methods/retail.xlsx">Product sales methodology</a>
        <a href="/tables">Foreign trade</a>
        <a href="/indices.csv">Sales index by product</a>
        <a href="/download/6">Annual retail sales by commodity</a>
        <a href="/reports/animal-feed-sales.csv">Animal feed sales</a></html>'''
    links = statistics_links(html, root + 'en/', root, 6)
    assert links[0]['url'] == root + 'download/6'
    assert root + 'reports/animal-feed-sales.csv' in {row['url'] for row in links}
    assert {root + p for p in ('export', 'rss/', 'ru/')}.isdisjoint(row['url'] for row in links)


def test_statistics_portal_offers_one_translation_for_an_unrecognized_language():
    from sales_manager.research.public_sources import statistics_links
    root = 'https://portal.example.org/'
    html = '<html lang="sv"><a href="/en/">English</a><a href="/ru/">Русский</a></html>'
    assert len(statistics_links(html, root, root, 6)) == 1
