"""Market pass completion and article ingestion with isolated network responses."""
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from sales_manager.research.providers import ProviderError, QuotaError, RateLimitError, SearchResult
from sales_manager.research.service import Paused, ResearchService
from sales_manager.research.market import market_assessment_facts, market_evidence
from sales_manager.storage import Store


@pytest.mark.parametrize('content_type,prefix,allowed', [
    ('application/pdf', b'%PDF-', True),
    ('application/octet-stream', b'PK\x03\x04', True),
    ('text/html', b'%PDF-', False),
    ('application/pdf', b'<html>', False),
])
def test_market_archive_replays_only_verified_large_statistics(tmp_path, monkeypatch, content_type, prefix, allowed):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'packaging'))
    from check_market_live import DocumentArchive, SnapshotError
    directory = tmp_path / 'responses'
    directory.mkdir()
    body = prefix + b'x' * 2_000_000
    (directory / 'table.txt').write_bytes(body)
    entry = dict(bytes=len(body), snapshot='table.txt', content_type=content_type, status=200)
    archive = DocumentArchive(tmp_path, tmp_path, [])
    url = 'https://survey.example/table'
    with pytest.raises(SnapshotError):
        archive._replay(entry, url, 2_000_000, binary_limit=5_000_000)
    options = dict(binary_limit=5_000_000, redirect_allowed=lambda target: target == url)
    if allowed:
        assert archive._replay(entry, url, 2_000_000, **options).content == body
    else:
        with pytest.raises(SnapshotError):
            archive._replay(entry, url, 2_000_000, **options)


def test_market_diagnostic_replays_documents_without_network(tmp_path, monkeypatch):
    import json
    from sales_manager.core import diagnostics
    from sales_manager.research.providers import RSSProvider
    from sales_manager.research.safe_http import SafeFetcher
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'packaging'))
    from check_market_live import check

    monkeypatch.setattr(diagnostics, 'configure_diagnostics', lambda directory: None)
    root = 'https://survey.example/'
    data = {'page': ('text/html', b'notice'), 'feed': ('application/rss+xml', b'<rss/>'),
            'xls': ('application/vnd.ms-excel', b'workbook'), 'pdf': ('application/pdf', b'%PDF-report'),
            'api': ('application/json', b'{"value":57}'), 'catalog': ('text/csv', b'year,value')}
    def request(fetcher, url, limit, **kwargs):
        fetcher.on_request(url)
        name = url.removeprefix(root)
        if name == 'robots.txt':
            return 404, {}, b''
        media, body = data[name]
        return 200, {'content-type': media}, body

    monkeypatch.setattr(SafeFetcher, '_request', request)
    monkeypatch.setattr(SafeFetcher, '_wait', lambda *_: None)
    def research(service, countries, emit, cancel):
        rss = service._providers()['rss']
        assert [row[0] for row in rss.market_inputs(countries)] == list(dict.fromkeys(RSSProvider.DEFAULT_URLS))
        assert not list(rss.market_expansion_inputs(countries))
        fetcher = service.fetcher
        assert fetcher.fetch(root + 'page').text == 'notice'
        assert fetcher.fetch_document(root + 'feed').text == '<rss/>'
        assert fetcher.fetch_spreadsheet(root + 'xls', max_bytes=1024).content == b'workbook'
        assert fetcher.fetch_statistics_pdf(root + 'pdf').content == b'%PDF-report'
        assert fetcher.fetch_public_json(root + 'api') == {'value': 57}
        assert fetcher.fetch_statistics_resource(root + 'catalog', root).content == b'year,value'
        return {'status': 'complete'}

    monkeypatch.setattr(ResearchService, 'research_market', research)
    origin = tmp_path / 'record'
    recorded = check(origin, countries=['Армения'], feeds_only=True)
    assert recorded['status'] == 'complete' and recorded['network_attempts'] == 7
    assert len(recorded['transport']) == 6
    # Older captures use .txt body names and infer the charset from Content-Type.
    item = recorded['transport'][0]
    (origin / 'responses' / item['snapshot']).rename(origin / 'responses' / 'old.txt')
    item['snapshot'] = 'old.txt'
    item.pop('charset')
    (origin / 'result.json').write_text(json.dumps(recorded), encoding='utf-8')
    monkeypatch.setattr(SafeFetcher, '_request', lambda *a, **k: pytest.fail('unexpected network'))
    replay = check(tmp_path / 'replay', replay_from=origin)
    assert replay['status'] == 'complete' and replay['countries'] == ['Армения']
    assert replay['network_attempts'] == replay['replay_missing'] == 0
    assert all(row['replayed'] for row in replay['transport'])
    (origin / 'responses' / 'old.txt').unlink()
    failed = check(tmp_path / 'incomplete', replay_from=origin)
    assert failed['network_attempts'] == 0 and failed['replay_missing'] == 1
    assert not failed['positive_control_passed']


@pytest.fixture
def service(tmp_path):
    store = Store(tmp_path / 'market.sqlite3')
    research = ResearchService(store, Mock(get=lambda *args: ''))
    yield research
    store.close()


def task(provider):
    return {'phase': 'search', 'provider': provider, 'query': 'кофе', 'country': 'Россия', 'market': True}


def test_unlisted_foreign_goods_are_saved_and_revalidated_without_ai(service, monkeypatch):
    year = datetime.now(timezone.utc).year
    cases = (
        ('Moldova', 'Молдова', 'membrane ceramice',
         f'În {year}, vânzările de membrane ceramice au crescut cu 9,5% în Moldova.'),
        ('Uzbekistan', 'Узбекистан', 'peristaltik nasoslar',
         f'{year}-yilda 2 400 peristaltik nasoslar Oʻzbekistonda sotildi.'),
        ('Armenia', 'Армения', 'կավե սալիկներ',
         f'Կավե սալիկներ վաճառքը Հայաստանում {year} թվականին աճել է 11%-ով։'),
    )
    published = datetime.now(timezone.utc).isoformat()
    results = [SearchResult(f'https://publisher.test/{market}', 'Report', text, published_at=published,
                            metadata={'syndicated_text': text}) for market, _, _, text in cases]
    providers = {'independent': object()}
    monkeypatch.setattr(service, '_search', lambda *_args, **_kwargs: results)
    countries = [country for _, country, _, _ in cases]
    service._run('market', None, countries,
                 [{'phase': 'search', 'provider': 'independent', 'query': 'market facts', 'country': '',
                   'selected_countries': countries, 'market': True}], providers, lambda _: None, None)
    facts = market_assessment_facts(service.store, countries)
    assert {(fact['product'], fact['country'], fact['value']) for fact in facts} == {
        (cases[0][2], 'Молдова', 9.5), (cases[1][2], 'Узбекистан', 2400), (cases[2][2], 'Армения', 11),
    }
    assert all(fact['excerpt'] in {case[3] for case in cases} for fact in facts)


def test_one_unavailable_source_finishes_and_keeps_details_in_diagnostics(service):
    good = Mock(search=Mock(return_value=[]))
    bad = Mock(search=Mock(side_effect=ProviderError('Сервер недоступен')))
    tasks = [task('good'), task('bad')]
    first = service._run('market', None, ['Россия'], tasks, {'good': good, 'bad': bad}, lambda _: None, None)
    assert first['status'] == 'complete'
    assert first['reason'] == 'sources_exhausted'
    assert 'BAD:' not in first['message']
    assert any('Сервер недоступен' in row['message'] for row in service.store.query('SELECT message FROM job_diagnostics'))
    assert 'Найдено товаров: 0' in first['message']
    assert first['successful_sources'] == []
    assert first['unavailable_sources'] == ['bad']
    assert service.store.one("SELECT COUNT(*) n FROM job_queue WHERE status='pending'")['n'] == 0
    service.store.execute("DELETE FROM settings WHERE key='search.bad_status'")
    bad.search.side_effect = None
    bad.search.return_value = []
    second = service._run('market', None, ['Россия'], tasks, {'good': good, 'bad': bad}, lambda _: None, None)
    assert second['run_id'] != first['run_id']
    assert second['status'] == 'complete'
    assert good.search.call_count == 1
    assert bad.search.call_count == 2
    assert first['sources_total'] == second['sources_total'] == 2
    assert first['live_sources'] == []
    assert second['cached_sources'] == [] and second['live_sources'] == []


def test_all_sources_unavailable_complete_without_fake_goods(service):
    bad = Mock(search=Mock(side_effect=ProviderError('Недоступен')))
    result = service._run('market', None, ['Россия'], [task('bad')], {'bad': bad}, lambda _: None, None)
    assert result['status'] == 'complete' and result['reason'] == 'sources_exhausted'
    assert service.store.one('SELECT status FROM job_queue')['status'] == 'failed'
    assert result['count'] == 0
    assert not service.store.query('SELECT * FROM products')
    saved = service.store.one('SELECT reason,message FROM job_runs')
    assert saved['reason'] == 'sources_exhausted'
    assert saved['message'] == result['message']
    assert 'BAD:' not in saved['message']
    assert any('Недоступен' in row['message'] for row in service.store.query('SELECT message FROM job_diagnostics'))


def test_request_batches_continue_automatically_and_summary_is_persisted(service):
    service.store.set_setting('search.request_limit', 1)
    def query(*args, **kwargs):
        service._checkpoint()
        service._requests += 1
        return []
    provider = Mock(search=query)
    tasks = [task('good'), {**task('good'), 'query': 'посуда'}]
    result = service._run('market', None, ['Россия'], tasks, {'good': provider}, lambda _: None, None)
    assert result['status'] == 'complete'
    assert result['requests'] == 2
    assert 'Источников подтверждения: 0' in result['message']
    assert 'Найдено товаров: 0' in result['message']
    assert service.store.one('SELECT message FROM job_runs')['message'] == result['message']
    assert service.store.one("SELECT COUNT(*) n FROM job_queue WHERE status='done'")['n'] == 2


def test_failed_rss_is_skipped_in_current_run_if_other_source_answered(service):
    rss = Mock(discover=Mock(side_effect=ProviderError('RSS не отвечает')))
    good = Mock(search=Mock(return_value=[]))
    tasks = [{**task('rss'), 'discover': True}, task('good')]
    first = service._run('market', None, ['Россия'], tasks, {'rss': rss, 'good': good}, lambda _: None, None)
    assert first['status'] == 'complete'
    assert 'RSS' not in first['message']
    assert any('RSS' in row['message'] for row in service.store.query('SELECT message FROM job_diagnostics'))
    assert rss.discover.call_count == 1 and good.search.call_count == 1
    assert not service.store.query("SELECT id FROM job_queue WHERE status='pending'")


def test_resumed_web_query_reconsiders_an_earlier_provider_after_key_replacement(service):
    keys = {'tavily_key': 'old-key', 'serper_key': 'same-key'}
    service.secrets.get = Mock(side_effect=lambda key, default='': keys.get(key, default))
    tavily = Mock(search=Mock(side_effect=QuotaError('Квота закончилась')))
    serper = Mock(search=Mock(side_effect=Paused('Достигнут лимит запросов.')))
    payload = {**task('web'), 'route': ['tavily', 'serper'], 'next_provider': 0}
    service.billing_blocked_sources = lambda: []  # Mock providers have no billing account.
    first = service._run('market', None, ['Россия'], [payload], {'tavily': tavily, 'serper': serper}, lambda _: None, None)
    assert first['status'] == 'interrupted'
    keys['tavily_key'] = 'new-key'
    tavily.search.side_effect = None
    tavily.search.return_value = []
    serper.search.side_effect = ProviderError('Serper недоступен')
    second = service._run('market', None, ['Россия'], [payload], {'tavily': tavily, 'serper': serper}, lambda _: None, None)
    assert second['run_id'] == first['run_id']
    assert second['status'] == 'complete'
    # Replaced credentials reopen an earlier failed provider in the saved route.
    assert tavily.search.call_count >= 2
    assert 'tavily' not in second['successful_sources']


def test_short_rate_limit_has_one_retry_and_long_delay_is_deferred(service):
    provider = Mock(search=Mock(side_effect=[RateLimitError('Пауза', retry_after=.001), []]))
    assert service._search('news', provider, 'кофе', 'Россия') == []
    assert provider.search.call_count == 2
    provider.search.side_effect = RateLimitError('Пауза', retry_after=60)
    with pytest.raises(RateLimitError):
        service._search('news', provider, 'посуда', 'Россия')
    assert provider.search.call_count == 3


def test_rss_article_body_provides_measurement_and_second_source_is_preserved(service):
    stamp = datetime.now(timezone.utc).isoformat()
    period = stamp[:7]
    body = f'В России за {period} продано 15000 смартфонов.'
    def page(url, country):
        source_id = service.store.put_source(url, 'Отчёт о рынке', body, stamp)
        return {'market_text': body, 'source_id': source_id}
    with patch.object(service, '_page', side_effect=page) as fetch:
        for url in ('https://one.example/report', 'https://two.example/report'):
            service._market_evidence(SearchResult(url, 'Рынок смартфонов', 'Подробности в статье.',
                'Россия', stamp, {'provider': 'rss'}), lambda _: None)
    assert fetch.call_count == 2
    observations = service.store.query('SELECT * FROM market_observations')
    assert len(observations) == 1
    assert observations[0]['metric'] == 'sales' and observations[0]['value'] == 15000
    assert len(service.store.query('SELECT * FROM market_observation_sources')) == 2
    ranking = service.market_ranking(['Россия'])
    assert not ranking['rows']
    product = ranking['unscored_groups'][0]
    assert len(market_evidence(service.store, product['id'], ['Россия'])) == 2
    assert not service.store.query("SELECT * FROM usage_log WHERE provider='gigachat'")


def test_rss_partial_failure_finishes_without_repeating_successful_feeds(service):
    rss = Mock(discover=Mock(return_value=[]), last_errors={'https://bad.example/rss': 'HTTP 503'})
    payload = {**task('rss'), 'discover': True, 'query': '*'}
    result = service._run('market', None, ['Россия'], [payload], {'rss': rss}, lambda _: None, None)
    assert result['status'] == 'complete'
    assert 'RSS' not in result['message']
    assert any('RSS' in row['message'] for row in service.store.query('SELECT message FROM job_diagnostics'))
    rss.discover.assert_called_once()
    assert service.store.one('SELECT status FROM job_queue')['status'] == 'done'
    again = service._run('market', None, ['Россия'], [payload], {'rss': rss}, lambda _: None, None)
    assert again['status'] == 'complete'
    assert rss.discover.call_count == 2  # A new explicit research run may retry.


def test_market_scheduler_uses_feed_discovery_not_encyclopedia_categories(service):
    providers = {name: Mock() for name in ('rss', 'mediawiki', 'wikidata', 'comtrade', 'catalog')}
    with patch.object(service, '_providers', return_value=providers), patch.object(service, '_run', return_value={}) as run:
        service.research_market(['Россия'])
    tasks = run.call_args.args[3]
    assert tasks[0]['provider'] == 'rss' and tasks[0]['discover']
    assert not any(t['provider'] == 'comtrade' for t in tasks)
    assert {t['provider'] for t in tasks} == {'rss'}


def test_public_basis_displays_own_factor_instead_of_generic_intro_or_neighbour_number():
    from sales_manager.research.market import _public_basis
    item = {'name': 'ювелирные украшения', 'period': '', 'published_at': '2026-11-13', 'country': 'Россия',
            'excerpt': 'Особенно заметно увеличился спрос на товары для дома, украшения и косметические наборы.\n'
                       'Заказы мужской одежды увеличились на 33,4%, женских украшений — в 2,6 раза.'}
    result = _public_basis(item)
    assert '2,6 раза' in result
    assert '33,4' not in result
    assert 'косметические наборы' not in result


def test_market_row_prefers_specific_saved_factor_to_generic_saved_intro(service):
    text = ('В России особенно заметно увеличился спрос на украшения и косметические наборы. '
            'Заказы женских украшений выросли в 2,6 раза.')
    stamp = datetime.now(timezone.utc).isoformat()
    service._market_evidence(SearchResult('https://report.example/retail', 'Отчёт о покупках', text,
        'Россия', stamp, {'official_statistics': True}), lambda _: None)
    ranking = service.market_ranking(['Россия'])
    jewelry = next(row for row in ranking['unscored_groups'] if row['name'] == 'ювелирные украшения')
    evidence = market_evidence(service.store, jewelry['id'], ['Россия'])[0]
    assert any('2,6 раза' in excerpt and 'косметические наборы' not in excerpt
               for excerpt in evidence['excerpts'])
    assert not ranking['rows']


@pytest.mark.parametrize('text', [
    '«Арнест» приобрел российские активы Reckitt Benckiser в сегменте бытовой химии.',
    'В России компания купила завод моющих средств за 100 млн рублей в 2026 году.',
    'Группа закрыла сделку по покупке российского подразделения, выпускающего моющие средства.',
])
def test_purchase_of_business_assets_is_not_demand_for_its_products(service, text):
    stamp = datetime.now(timezone.utc).isoformat()
    service._market_evidence(SearchResult('https://report.example/deal', 'Сделка с активами', text,
        'Россия', stamp, {'official_statistics': True}), lambda _: None)
    assert not service.market_ranking(['Россия'])['rows']
    assert not service.store.query('SELECT * FROM market_observations')


@pytest.mark.parametrize('text', [
    'В России за 2026 год россияне купили на 19% новых ноутбуков, чем годом ранее.',
    'В России за 2026 год ноутбуки покупают на 19% хуже, чем в 2025 году.',
    'В России продажи ноутбуков в 2026 году сильно просели.',
])
def test_decline_or_incomplete_comparison_is_not_a_positive_laptop_signal(service, text):
    stamp = datetime.now(timezone.utc).isoformat()
    service._market_evidence(SearchResult('https://report.example/laptops', 'Ноутбуки в России', text,
        'Россия', stamp, {'official_statistics': True}), lambda _: None)
    assert not service.market_ranking(['Россия'])['rows']


def test_actual_product_purchase_survives_corporate_transaction_filter(service):
    stamp = datetime.now(timezone.utc).isoformat()
    text = f'В России за {stamp[:7]} компания приобрела 500 ноутбуков для сотрудников.'
    service._market_evidence(SearchResult('https://report.example/purchase', 'Закупка ноутбуков', text,
        'Россия', stamp, {'official_statistics': True}), lambda _: None)
    result = service.market_ranking(['Россия'])
    assert not result['rows']
    assert [row['name'] for row in result['unscored_groups']] == ['ноутбук']
    assert service.store.query('SELECT metric,value FROM market_observations') == [
        {'metric': 'purchases', 'value': 500}]
