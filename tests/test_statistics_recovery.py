"""Directory, HTTP and provenance contracts for discovered statistical series."""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from sales_manager.research.geography import COUNTRIES
from sales_manager.research.providers import RSSProvider
from sales_manager.research.public_sources import statistics_links, statistics_publisher_url
from sales_manager.research.safe_http import DnsFetchError, FetchError, SafeFetcher
from sales_manager.research.service import ResearchService, STATISTICS_BRANCHES, STATISTICS_PORTAL_LIMIT
from sales_manager.research.statistics import (
    DiscoveredTable, discovered_table_facts, statistics_kind, statistics_snapshot_current,
)
from sales_manager.storage import Store


PORTAL = 'https://office.example/'
COUNTRY = 'Армения'
TITLE = 'Annual retail sales by product'
DOCUMENT = PORTAL + 'archive/old.csv'


def service_for(store):
    return ResearchService(store, SimpleNamespace(get=lambda _, default='': default))


def test_offices_keep_independent_sections_and_normalize_only_real_aliases():
    links = ['http://WWW.Example.org.:80/en/', 'https://example.org:443/', 'https://example.org/hy/',
             'https://example.org/agency-a/', 'https://example.org/en/agency-a',
             'https://example.org/agency-b', 'https://www.bank.example.org:443/',
             'https://office.example:80/', 'http://user@unsafe.example/', 'https://@unsafe.example/',
             'https://example.org/logout', 'https://bad.local/', None]
    offices = RSSProvider.office_addresses(COUNTRY, links)
    assert offices == RSSProvider.office_addresses(COUNTRY, reversed(links))
    assert offices == ('https://example.org/hy/', 'https://www.bank.example.org/',
                       'https://example.org/agency-a/', 'https://example.org/agency-b')
    assert RSSProvider.office_addresses(COUNTRY, ['http://пример.рф/']) == ('https://xn--e1afmkfd.xn--p1ai/',)


def test_merge_both_directories_before_limiting_work_and_keep_origins(tmp_path):
    directories = RSSProvider.STATISTICS_DIRECTORIES
    offices = ''.join(f'<a href="https://portal{i}.example/">office</a>' for i in range(6))
    first = ('<table><tr><th>Code</th><th>Name</th><th>National Implementing Agency</th></tr>'
             f'<tr><td>ARM</td><td>Armenia</td><td>{offices}</td></tr></table>')
    second = ('<table><tr><td><p><b>Armenia</b></p>'
              '<a href="https://www.portal1.example/hy/">https://portal1.example</a>'
              '<a href="https://new.example/hy/">https://new.example</a></td></tr></table>')
    pages = dict(zip(directories, (first, second)))
    provider = Mock()
    provider.fetch.side_effect = lambda url: dict(url=url, text=pages[url])
    with closing(Store(tmp_path / 'merge.sqlite3')) as store:
        service = service_for(store)
        service._enqueue = Mock()
        item = service._market_feed_task(directories[0], 'statistics_directory', COUNTRY, [COUNTRY])
        service._market_input(1, provider, item, lambda _: None)
        tasks = [args[1] for args, _ in service._enqueue.call_args_list]
        assert len(tasks) == STATISTICS_PORTAL_LIMIT
        assert {t['statistics_portal'] for t in tasks} >= {'https://new.example/hy/', 'https://www.portal1.example/hy/'}
        assert all(t['query'] == t['statistics_portal'] and t['statistics_offices'] == len(tasks) for t in tasks)
        assert len(service._statistics_directory(provider, directories[0])[COUNTRY]) == 6
        restarted = service_for(store)
        restarted._enqueue = Mock()
        restarted._market_input(1, provider, item, lambda _: None)
        assert restarted._enqueue.call_args_list == service._enqueue.call_args_list
        assert provider.fetch.call_count == len(directories)
        for count, branches in STATISTICS_BRANCHES.items():
            total = frontier = count
            for fanout in branches:
                frontier *= fanout
                total += frontier
            assert total <= 32


def test_catalog_recognizes_format_only_anchors_and_preserves_series_name():
    html = '''<a href="/news/2026">Sales news</a>
        <a href="/statistics.pdf">Yearbook of foreign trade</a>
        <div role="row"><div>Annual retail sales by type of goods</div>
        <div>11.10.2025</div><div>25 MB <a href="/api/1/file/">XLSX</a></div></div>
        <a href="/bad">Sales index by item</a>'''
    first, = statistics_links(html, PORTAL, PORTAL, 1)
    assert first == dict(url=PORTAL + 'api/1/file/', title='Annual retail sales by type of goods')


def test_extensionless_download_checks_redirect_encoding_robots_and_publisher(monkeypatch):
    fetcher = SafeFetcher()
    visited = []
    destination = 'https://data.office.example:443/docs/Свод 1.xlsx'
    def request(url, limit, **kwargs):
        visited.append(url)
        if url.endswith('/robots.txt'):
            return 200, {}, b'User-agent: *\nDisallow: /forbidden'
        if url.endswith('/download'):
            return 302, {'location': destination.encode('utf-8').decode('latin1')}, b''
        return 200, {'content-type': 'application/octet-stream'}, b'PK\x03\x04'
    monkeypatch.setattr(fetcher, '_request', request)
    monkeypatch.setattr(fetcher, '_wait', lambda _: None)
    result = fetcher.fetch_statistics_resource(PORTAL + 'download', PORTAL)
    assert visited[0] == PORTAL + 'robots.txt'
    assert visited[-2] == 'https://data.office.example/robots.txt'
    assert result.url.endswith('/docs/%D0%A1%D0%B2%D0%BE%D0%B4%201.xlsx')
    for destination in ('https://data.office.example/forbidden/a.xlsx', 'https://user@office.example/file',
                        'https://office.example.evil.org/', 'https://office.example:80/path',
                        'http://office.example/other', 'https://[bad', '//192.168.10.1/secret',
                        'https://bad office.example/page', '/file\r\nX-Header: test'):
        previous = len(visited)
        with pytest.raises(FetchError):
            fetcher.fetch_statistics_resource(PORTAL + 'download', PORTAL)
        assert visited[previous:] == [PORTAL + 'download']
    assert not statistics_publisher_url('https://office.example/%6cogin', PORTAL)


@pytest.mark.parametrize('declared', [True, False])
@pytest.mark.parametrize('prefix,mime,allowed', [
    (b'%PDF-', 'application/pdf', True),
    (b'PK\x03\x04', 'application/octet-stream', True),
    (b'PK\x03\x04', 'text/html', False),
    (b'<html>', 'application/pdf', False),
    (b'ordinary', 'text/csv', False),
])
def test_binary_ceiling_requires_mime_and_magic_and_always_counts_streamed_bytes(
        monkeypatch, declared, prefix, mime, allowed):
    from sales_manager.research import safe_http
    fetcher = SafeFetcher()
    fetcher.max_bytes = 24
    fetcher._binary_limit = 64
    monkeypatch.setattr(fetcher, '_check_robots', lambda url: None)
    monkeypatch.setattr(safe_http, 'public_addresses', lambda *_: ['93.184.215.14'])
    def connect(*_):
        stream = BytesIO(body)
        headers = [('Content-Type', mime)]
        if declared:
            headers.append(('Content-Length', str(len(body))))
        response = Mock(status=200, read=stream.read, getheaders=lambda: headers)
        return Mock(sock=None, getresponse=lambda: response)
    monkeypatch.setattr(safe_http, '_PinnedHTTPS', connect)
    body = prefix.ljust(64, b'x')
    if allowed:
        assert fetcher.fetch_statistics_resource(PORTAL + 'download', PORTAL).content == body
    else:
        with pytest.raises(FetchError):
            fetcher.fetch_statistics_resource(PORTAL + 'download', PORTAL)
    with pytest.raises(FetchError):
        fetcher.fetch(PORTAL)
    body += b'y'
    with pytest.raises(FetchError):
        fetcher.fetch_statistics_resource(PORTAL + 'download', PORTAL)


def test_oversized_archive_rejected_before_parsing_and_worksheet_can_be_cancelled():
    contents = BytesIO()
    with ZipFile(contents, 'w', compression=ZIP_DEFLATED) as archive:
        archive.writestr('xl/worksheets/sheet1.xml', b'A' * 32_000_001)
    with pytest.raises(FetchError, match='объём'):
        discovered_table_facts(contents.getvalue(), DOCUMENT, COUNTRY, date(2026, 1, 1))
    with closing(Workbook()) as book:
        for i in range(200):
            book.active.append(['x', i])
        contents = BytesIO()
        book.save(contents)
    checkpoint = Mock(side_effect=[None, None, None, RuntimeError('cancel')])
    with pytest.raises(RuntimeError, match='cancel'):
        discovered_table_facts(contents.getvalue(), DOCUMENT, COUNTRY, date(2026, 1, 1), checkpoint=checkpoint)


@pytest.mark.parametrize('country', COUNTRIES)
def test_series_identity_uses_publisher_section_parent_and_unique_label(country):
    def key(url=DOCUMENT, label=TITLE, portal=PORTAL, parent=PORTAL + 'catalog'):
        return DiscoveredTable(url, country, 'Page title', portal, label, parent).source_key
    rotated = PORTAL + 'releases/v3.xlsx'
    assert key() == key(rotated, ' ANNUAL  retail SALES by product (550 KB)', 'https://www.office.example/en/')
    assert key() != key(parent=PORTAL + 'districts')
    assert key() != key(portal=PORTAL + 'independent-office')
    assert key() != key(label='Retail sales by category')
    assert key() != key(portal='https://other.example/')
    assert key(label='Download XLSX') != key(rotated, label='Download XLSX')
    assert key(label='') != key(rotated, label='')
    assert country in key()


def test_restore_correct_series_from_database_after_restart_and_directory_outage(tmp_path):
    path = tmp_path / 'snapshot.sqlite3'
    source = DiscoveredTable(DOCUMENT, COUNTRY, 'Annual data', PORTAL, TITLE)
    as_of = datetime.now(timezone.utc).date()
    year = as_of.year - 1
    assert statistics_kind(source) == 'discovered_table'
    assert statistics_snapshot_current('discovered_table', str(year), as_of)
    for invalid in (None, '', str(year - 1), str(year + 2), year, f'{year}-01'):
        assert not statistics_snapshot_current('discovered_table', invalid, as_of)
    csv = f'Product;Country;Year;Sales (units)\ncoffee;AM;{year};182'.encode()
    facts = discovered_table_facts(csv, DOCUMENT, COUNTRY, as_of)
    provenance = f'Документ статистики · {DOCUMENT}\nПортал статистики · {PORTAL}'
    with closing(Store(path)) as store:
        service_for(store)._store_statistics_snapshot(source, DOCUMENT, facts, provenance)
    with closing(Store(path)) as store:
        service = service_for(store)
        service._save_statistical_source = Mock()
        restored = service._save_statistical_source
        failure = DnsFetchError('DNS')
        for request in (None, DiscoveredTable(PORTAL, COUNTRY, 'Portal', PORTAL),
                        DiscoveredTable(PORTAL + 'new.csv', COUNTRY, 'New name', PORTAL, TITLE)):
            assert service._restore_discovered(COUNTRY, [COUNTRY], as_of, lambda _: None, failure, request)
            target, values, _, cached, _ = restored.call_args.args
            assert target.url == DOCUMENT and values == facts and cached
            assert restored.call_args.kwargs['provenance'].startswith('Проверенный снимок из хранилища')
        assert not service._restore_discovered('Россия', ['Россия'], as_of, lambda _: None, failure)
        foreign = DiscoveredTable('https://other.example/', COUNTRY, TITLE, 'https://other.example/')
        assert not service._restore_discovered(COUNTRY, [COUNTRY], as_of, lambda _: None, failure, foreign)
        for days, expected in ((180, True), (181, False), (-1, False), (0, True)):
            stamp = datetime.now(timezone.utc) - timedelta(days=days)
            store.execute('UPDATE statistics_snapshots SET fetched_at=?', (stamp.isoformat(),))
            assert bool(service._statistics_snapshot(source, as_of)) == expected
        store.execute('UPDATE statistics_snapshots SET facts=?', ('{"bad":null}',))
        assert not service._statistics_snapshot(source, as_of)
        next(iter(facts.values()))[0]['value'] = 99999
        store.execute('UPDATE statistics_snapshots SET facts=?', (json.dumps(facts),))
        assert not service._statistics_snapshot(source, as_of)
