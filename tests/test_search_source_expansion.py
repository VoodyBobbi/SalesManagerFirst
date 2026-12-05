"""Published feed expansion and product kinds independent of a shared brand."""
from unittest.mock import Mock

import pytest

from sales_manager.research.normalization import is_plausible_product_name, matches_product, normalize_product, product_candidates
from sales_manager.research.providers import RSSProvider


@pytest.mark.parametrize('name,kind', [
    ('Samsung Galaxy S26', 'смартфон'),
    ('Samsung Galaxy Tab S10', 'планшет'),
    ('Samsung Galaxy Watch 8', 'умные часы'),
    ('Samsung Galaxy Buds 3', 'наушники'),
    ('Пылесос Dyson V15', 'пылесос'),
])
def test_shared_brand_does_not_collapse_product_kinds(name, kind):
    assert normalize_product(name) == kind
    assert product_candidates(name) == [kind]


def test_brand_alone_is_not_evidence_of_a_product_kind():
    assert normalize_product('Фен Dyson Supersonic') != 'пылесос'
    assert 'пылесос' not in product_candidates('Продажи фенов Dyson выросли в России.')
    assert 'смартфон' not in product_candidates('Samsung Galaxy Book и Galaxy Ring')


def test_previous_defaults_upgrade_but_custom_feeds_are_preserved():
    assert RSSProvider.effective_urls(RSSProvider.RELEASE_140_URLS) == RSSProvider.DEFAULT_URLS
    custom = RSSProvider.RELEASE_140_URLS + ['https://my.example/feed']
    assert RSSProvider.effective_urls(custom) == custom


def test_additional_feeds_are_loaded_once_and_failures_do_not_hide_later_feeds():
    from sales_manager.research.safe_http import FetchError
    urls = [f'https://source{i}.example/feed' for i in range(11)]

    def document(url):
        if url == urls[0]:
            raise FetchError('Source unavailable')
        return {'url': url, 'text': '<rss><channel><item>'
                '<title>В России выросли продажи планшетов</title>'
                f'<link>{url}/article</link></item></channel></rss>'}

    fetch = Mock(side_effect=document)
    provider = RSSProvider(fetch, urls)
    result = provider.discover('Россия', limit=100)
    assert len(result) == 10
    assert fetch.call_count == 11
    assert provider.last_responded == 10
    assert provider.last_attempted == 11
    assert provider.last_errors == {urls[0]: 'Source unavailable'}
    provider.search('планшет', 'Россия')
    assert fetch.call_count == 11


def test_feed_discovery_accepts_only_explicit_same_origin_links():
    from sales_manager.research.extraction import discover_feed_links
    html = '''<link rel="alternate" type="application/rss+xml" href="/feed.xml">
        <link rel="alternate" type="application/atom+xml" href="https://other.example/feed">
        <link rel="alternate" type="application/rss+xml" href="http://news.example/insecure">
        <link rel="alternate" type="application/rss+xml" href="https://news.example:8888/feed">
        <link rel="alternate" type="application/rss+xml" href="https://news.example:bad/feed">
        <link rel="alternate" type="text/html" href="/not-a-feed">
        <link rel="alternate" type="application/rss+xml" href="/feed.xml">'''
    assert discover_feed_links(html, 'https://news.example/') == ['https://news.example/feed.xml']


def test_regional_feed_is_discovered_only_for_selected_country():
    regional = 'https://www.inform.kz/feed.xml'
    def document(url):
        if url == 'https://www.inform.kz/':
            return {'url': url, 'text': '<link rel="alternate" type="application/rss+xml" href="/feed.xml">'}
        if url == regional:
            return {'url': url, 'text': '<rss><channel><item><title>Кофе в Казахстане</title>'
                    '<link>https://www.inform.kz/article</link></item></channel></rss>'}
        return {'url': url, 'text': '<rss><channel/></rss>'}
    fetch = Mock(side_effect=document)
    provider = RSSProvider(fetch)
    assert provider.discover('Россия') == []
    assert not any(call.args[0] == regional for call in fetch.call_args_list)
    results = provider.discover('Казахстан')
    assert [item.url for item in results] == ['https://www.inform.kz/article']
    provider.discover('Казахстан')
    assert sum(call.args[0] == regional for call in fetch.call_args_list) == 1


@pytest.mark.parametrize('product,text', [
    ('معدات المختبر', 'توريد معدات المختبر'), ('实验设备', '采购实验设备'),
    ('เครื่องมือแพทย์', 'จัดซื้อเครื่องมือแพทย์'), ('máy bơm', 'cung cấp máy bơm'),
])
def test_explicit_products_match_unicode_scripts(product, text):
    assert is_plausible_product_name(product) and matches_product(product, text)
