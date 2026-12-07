from unittest.mock import Mock

import pytest

from sales_manager.research.quota import fetch_quota


def test_tavily_remaining_uses_both_plan_and_key_without_paygo():
    request = Mock(return_value={'key': {'limit': 1000, 'usage': 100},
                                 'account': {'plan_limit': 1000, 'plan_usage': 800,
                                             'paygo_limit': 9999, 'paygo_usage': 0}})
    assert fetch_quota('tavily', 'private-key', request) == 200
    assert request.call_args.args == ('GET', 'https://api.tavily.com/usage')
    assert request.call_args.kwargs['headers']['Authorization'] == 'Bearer private-key'
    request.return_value['key']['usage'] = 950
    assert fetch_quota('tavily', 'private-key', request) == 50
    request.return_value['key']['usage'] = 1001
    assert fetch_quota('tavily', 'private-key', request) == 0


def test_firecrawl_uses_server_remaining_without_subtracting_local_usage():
    request = Mock(return_value={'success': True, 'data': {'remainingCredits': 87}})
    assert fetch_quota('firecrawl', 'private-key', request) == 87
    assert request.call_args.args == ('GET', 'https://api.firecrawl.dev/v2/team/credit-usage')


@pytest.mark.parametrize('value', [None, True, -1, '100', float('nan'), float('inf')])
def test_invalid_balance_is_unknown_not_fabricated(value):
    request = Mock(return_value={'success': True, 'data': {'remainingCredits': value}})
    assert fetch_quota('firecrawl', 'key', request) is None


def test_unsupported_or_keyless_quota_never_issues_request():
    request = Mock()
    assert fetch_quota('serper', 'key', request) is None
    assert fetch_quota('firecrawl', '', request) is None
    request.assert_not_called()


def test_partial_tavily_account_is_unknown():
    request = Mock(return_value={'key': {'limit': 1000, 'usage': 10}})
    assert fetch_quota('tavily', 'key', request) is None


@pytest.mark.parametrize(('outcome', 'remaining'), [
    ('cancel_before_send', 10), ('connect_failure', 10), ('rate_limit', 10),
    ('timeout_after_send', 9), ('successful', 9), ('server_exhausted', 0),
])
def test_tavily_only_returns_credits_for_known_unbilled_outcomes(tmp_path, monkeypatch, outcome, remaining):
    import time
    from sales_manager.research import service as module
    from sales_manager.research.access import verify_free_access
    from sales_manager.research.providers import QuotaError, RateLimitError, TavilyProvider, TransientProviderError, UncertainDispatchError
    from sales_manager.storage import Store

    store = Store(tmp_path / 'quota.sqlite3')
    service = module.ResearchService(store, Mock(get=lambda _name: 'test-key'))
    account = {'key': {'usage': 0, 'limit': 10}, 'account': {'current_plan': 'Researcher',
               'plan_usage': 0, 'plan_limit': 1000, 'paygo_usage': 0, 'paygo_limit': 0}}
    setting = 'search.tavily_free_access'
    store.set_setting(setting, verify_free_access('tavily', 'test-key', Mock(return_value=account)))
    provider = TavilyProvider('test-key', service._json)

    error = None
    if outcome == 'cancel_before_send':
        error = module.Paused('Отменено')
        monkeypatch.setattr(service, '_provider_request', Mock(side_effect=error))
    elif outcome == 'connect_failure':
        error = TransientProviderError('Не подключено')
        error.request_not_sent = True
    elif outcome == 'rate_limit':
        error = RateLimitError('Слишком много запросов')
        error.http_status = 429
    elif outcome == 'timeout_after_send':
        error = TransientProviderError('Время ожидания истекло')
    elif outcome == 'server_exhausted':
        error = QuotaError('Квота исчерпана')
        error.http_status = 432

    request = Mock(side_effect=error, return_value={'results': []})
    monkeypatch.setattr(module, 'json_http', request)
    if error is not None:
        with pytest.raises(UncertainDispatchError if outcome == 'timeout_after_send' else type(error)):
            provider.search('ноутбуки', 'Россия')
    else:
        assert provider.search('ноутбуки', 'Россия') == []
        assert store.one("SELECT credits FROM usage_log WHERE provider='tavily'")['credits'] == 1
    proof = store.get_setting(setting)
    assert proof['remaining'] == remaining

    if outcome == 'timeout_after_send':
        service._active_run_id = 42  # New run, same unknown dispatch.
        with pytest.raises(module.ProviderError, match='ещё не подтверждён'):
            provider.search('ноутбуки', 'Россия')
        request.assert_called_once()
        store.set_setting(setting, {**proof, 'recheck_after': time.time() - 1})
        request.side_effect = None
        request.return_value = account
        assert service._verify_access('tavily', 'test-key')['remaining'] == 9
        assert request.call_args.args == ('GET', 'https://api.tavily.com/usage')
        request.return_value = {'results': []}
        assert provider.search('фильтры', 'Россия') == []
        assert request.call_args.args == ('POST', 'https://api.tavily.com/search')
    store.close()


@pytest.mark.parametrize('balance', [None, 0, 980])
def test_unproven_billing_blocks_source_regardless_of_quota(tmp_path, balance):
    from sales_manager.research.service import ResearchService
    from sales_manager.research.providers import ProviderError
    from sales_manager.storage import Store
    store = Store(tmp_path / 'quota.sqlite3')
    keys = {'tavily_key': 'controlled-secret'}
    service = ResearchService(store, Mock(get=lambda name, default='': keys.get(name, default)))
    store.set_setting('search.tavily_enabled', True)
    store.set_setting('search.free_confirmed', True)
    # A previous check, even if it reported available quota, is not proof
    # that the provider cannot bill the account on the next request.
    service._record_status('tavily')
    state = store.get_setting('search.tavily_status')
    state['quota'] = balance
    store.set_setting('search.tavily_status', state)
    service._json = Mock()
    # Only a non-search account inspection is permitted before a free billing
    # mode is proved; the old quota field/checkbox remains insufficient.
    service._access_request = Mock(return_value={
        'key': {'limit': 1000, 'usage': 0},
        'account': {'plan_limit': 1000, 'plan_usage': 0,
                    'paygo_limit': 1000, 'paygo_usage': 0}})
    with pytest.raises(ProviderError, match='бесплатный тариф'):
        service.test_provider('tavily')
    state = service.provider_status('tavily')
    assert state['status'] == 'Отключён: оплата не проверена'
    assert state['quota'] is None
    service._json.assert_not_called()
    service._access_request.assert_called_once()
    assert 'tavily' not in service._providers()
    assert 'controlled-secret' not in str(store.query('SELECT * FROM settings'))
    keys['tavily_key'] = 'rotated-secret'
    assert service.provider_status('tavily')['quota'] is None
    store.close()


def test_tavily_check_only_reads_free_allowance(tmp_path, monkeypatch):
    from sales_manager.research.service import ResearchService
    from sales_manager.storage import Store

    store = Store(tmp_path / 'quota.sqlite3')
    service = ResearchService(store, Mock(get=lambda _name: 'test-key'))
    inspection = Mock(return_value={
        'key': {'limit': 10, 'usage': 2},
        'account': {'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 2,
                    'paygo_limit': 0, 'paygo_usage': 0},
    })
    search = Mock(side_effect=AssertionError('The test button may not make a search.'))
    monkeypatch.setattr(service, '_access_request', inspection)
    monkeypatch.setattr(service, '_json', search)
    try:
        assert 'Остаток: 8' in service.test_provider('tavily')
        inspection.assert_called_once()
        assert inspection.call_args.args == ('GET', 'https://api.tavily.com/usage')
        search.assert_not_called()
        state = service.provider_status('tavily')
        assert state['quota'] == 8 and state['status'] == 'Доступ подтверждён'
        assert state['operation_verified'] is False
    finally:
        store.close()


@pytest.mark.parametrize(('plan_usage', 'key_usage', 'expected'), [(990, 1, 9), (1, 8, 1)])
def test_tavily_rebases_independent_counter_without_releasing_uncertain_debit(plan_usage, key_usage, expected):
    from sales_manager.research.access import reconcile_tavily_allowance, verify_free_access

    account = {'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 990,
               'paygo_usage': 0, 'paygo_limit': 0}
    key = {'usage': 8, 'limit': 10}
    previous = verify_free_access('tavily', 'key', Mock(return_value={'account': account, 'key': key}))
    previous.update(key_usage_floor=9, plan_usage_floor=991, remaining=1)
    if key_usage == 1:
        key['limit'] = 20  # The latest key limit applies to the new counter.
    key['usage'], account['plan_usage'] = key_usage, plan_usage
    refreshed = verify_free_access('tavily', 'key', Mock(return_value={'account': account, 'key': key}))
    resolved = reconcile_tavily_allowance(refreshed, previous)
    assert resolved['remaining'] == expected
    assert resolved['key_usage_floor'] == key_usage + 1
    assert resolved['plan_usage_floor'] == plan_usage + 1


def test_tavily_concurrent_rejection_releases_only_its_own_credit(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sales_manager.research import service as module
    from sales_manager.research.access import verify_free_access
    from sales_manager.research.providers import TavilyProvider, TransientProviderError
    from sales_manager.storage import Store

    store = Store(tmp_path / 'quota.sqlite3')
    secrets = Mock(get=lambda _name: 'test-key')
    setting = 'search.tavily_free_access'
    account = {'key': {'usage': 0, 'limit': 2}, 'account': {'current_plan': 'Researcher',
               'plan_usage': 0, 'plan_limit': 1000, 'paygo_usage': 0, 'paygo_limit': 0}}
    store.set_setting(setting, verify_free_access('tavily', 'test-key', Mock(return_value=account)))
    started, finish = Event(), Event()

    def request(method, url, **kwargs):
        if kwargs['json']['query'] == 'первый':
            started.set()
            assert finish.wait(5)
            return {'results': []}
        assert store.get_setting(setting)['remaining'] == 0
        error = TransientProviderError('Не подключено')
        error.request_not_sent = True
        raise error

    def search(query):
        service = module.ResearchService(store, secrets)
        try:
            return TavilyProvider('test-key', service._json).search(query, 'Россия')
        finally:
            store.close()

    monkeypatch.setattr(module, 'json_http', request)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(search, 'первый')
        try:
            assert started.wait(5)
            with pytest.raises(TransientProviderError):
                search('второй')
            assert store.get_setting(setting)['remaining'] == 1
        finally:
            finish.set()
        assert running.result(timeout=5) == []
    assert store.get_setting(setting)['remaining'] == 1
    assert store.one("SELECT SUM(credits) n FROM usage_log WHERE provider='tavily'")['n'] == 1
    store.close()
