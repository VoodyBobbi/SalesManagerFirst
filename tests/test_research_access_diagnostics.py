import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sales_manager.research import service as research_module
from sales_manager.research.access import verify_free_access
from sales_manager.research.providers import InvalidKeyError, NoSourcesError, RateLimitError
from sales_manager.research.registry import ADAPTERS
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store
from sales_manager.ui.app import Window


@pytest.fixture
def research(tmp_path):
    store = Store(tmp_path / 'access.sqlite3')
    key = 'controlled-key'
    secrets = SimpleNamespace(get=lambda name, default='': key if name == 'tavily_key' else default,
                              warnings=[])
    store.set_setting('search.automatic_sources_v2', True)
    for name in ADAPTERS:
        store.set_setting(f'search.{name}_enabled', name == 'tavily')
    account = {'account': {'current_plan': 'Researcher', 'plan_limit': 100, 'plan_usage': 0,
                           'paygo_limit': 0, 'paygo_usage': 0}, 'key': {'limit': 100, 'usage': 0}}
    proof = verify_free_access('tavily', key, Mock(return_value=account))
    proof.update(checked_at=time.time() - 601, expires_at=time.time() - 1)
    store.set_setting('search.tavily_free_access', proof)
    yield ResearchService(store, secrets)
    store.close()


@pytest.mark.parametrize('kind', ['market', 'companies'])
@pytest.mark.parametrize('error_class, reason', [
    (InvalidKeyError, 'Ключ неверный или отозван'),
    (RateLimitError, 'Временное ограничение запросов'),
])
def test_refresh_failure_explains_why_no_source_can_run(research, monkeypatch, kind, error_class, reason):
    request = Mock(side_effect=error_class(reason))
    monkeypatch.setattr(research_module, 'json_http', request)
    if kind == 'companies':
        product = research.store.ensure_product('кофе')
        result = research.find_companies(product['id'], ['Россия'])
    else:
        result = research.research_market(['Россия'])

    assert result['count'] == 0
    assert reason in research.provider_status('tavily')['message']
    assert reason not in result['message']
    stored = research.store.one('SELECT message FROM job_runs WHERE id=?', (result['run_id'],))
    assert reason not in stored['message']
    diagnostics = research.store.query('SELECT message FROM job_diagnostics WHERE run_id=? AND provider=?',
                                       (result['run_id'], 'tavily'))
    assert any(reason in row['message'] for row in diagnostics)
    expected = ({'market': 'source_cooldown_exhausted', 'companies': 'company_sources_limited'}
                if error_class is RateLimitError else
                {'market': 'sources_exhausted', 'companies': 'sources_unavailable'})
    assert result['status'] == 'complete' and result['reason'] == expected[kind]

    assert request.call_count == 1
    assert request.call_args.args == ('GET', 'https://api.tavily.com/usage')
    assert research.store.get_setting('search.tavily_free_access') == {}
    assert research.store.one('SELECT id FROM job_runs')['id'] == result['run_id']


def test_refresh_failure_leaves_available_source_running(research, monkeypatch):
    research.store.set_setting('search.rss_enabled', True)
    feed = Mock(last_errors={})
    feed.discover.return_value = []
    monkeypatch.setattr(research_module, 'RSSProvider', lambda *args: feed)
    request = Mock(side_effect=InvalidKeyError('Ключ неверный или отозван'))
    monkeypatch.setattr(research_module, 'json_http', request)

    result = research.research_market(['Россия'])

    assert result['successful_sources'] == []  # a valid empty feed supplied no data
    request.assert_called_once()
    feed.discover.assert_called_once()


def test_search_retry_in_ui_preserves_saved_provider_diagnostic(research, monkeypatch, qtbot):
    request = Mock(side_effect=InvalidKeyError('Ключ неверный или отозван'))
    monkeypatch.setattr(research_module, 'json_http', request)
    window = Window(store=research.store, secrets=research.secrets)
    qtbot.addWidget(window)
    window.timer.stop()
    window.startup_mail_timer.stop()

    window.start_market()
    qtbot.waitUntil(lambda: not window.workers, timeout=5000)
    assert 'Ключ неверный' not in window.market_research_notice.text()
    assert 'Ключ неверный или отозван' in research.provider_status('tavily')['message']

    window.clear_guide()
    window.start_market()
    assert window.action_notice.text()
    assert not window.workers
    request.assert_called_once()


@pytest.mark.parametrize('paygo', [0, 10])
def test_transient_tavily_access_retries_after_cooldown_and_rechecks_free_mode(research, monkeypatch, paygo):
    account = {'account': {'current_plan': 'Researcher', 'plan_limit': 100, 'plan_usage': 0,
                           'paygo_limit': paygo, 'paygo_usage': 0}, 'key': {'limit': 100, 'usage': 0}}
    request = Mock(side_effect=[RateLimitError('Временное ограничение запросов', retry_after=60)] + [account] * 3)
    search = Mock(return_value={'results': []})
    monkeypatch.setattr(research_module, 'json_http', request)
    monkeypatch.setattr(research_module, 'CATEGORIES', {'Напитки': ['кофе']})
    monkeypatch.setattr(research, '_json', search)

    for _ in range(2):
        result = research.research_market(['Россия'])
        assert result['reason'] == 'source_cooldown_exhausted'
        assert 'Временное ограничение запросов' in research.provider_status('tavily')['message']
        assert 'Временное ограничение' not in result['message']
    request.assert_called_once()
    search.assert_not_called()
    assert research.store.get_setting('search.tavily_free_access') == {}
    assert 'tavily' not in research.available_sources('market')
    assert 'tavily' in research.configured_sources('market')
    status = research.store.get_setting('search.tavily_status')
    research.store.set_setting('search.tavily_status', {**status, 'retry_until': time.time() - 1})
    research.store.execute("UPDATE job_queue SET payload=json_remove(payload,'$.ready_at','$.lane_ready_at')")

    if paygo:
        result = research.research_market(['Россия'])
        assert 'Pay-as-you-go' in research.provider_status('tavily')['message']
        search.assert_not_called()
    else:
        assert research.research_market(['Россия'])['successful_sources'] == []
        assert search.call_args.args[:2] == ('POST', 'https://api.tavily.com/search')
    assert all(call.args == ('GET', 'https://api.tavily.com/usage') for call in request.call_args_list)


def test_replacement_tavily_key_is_checked_without_inheriting_old_proof(research, monkeypatch):
    request = Mock(side_effect=RateLimitError('Временное ограничение запросов'))
    monkeypatch.setattr(research_module, 'json_http', request)
    assert research.research_market(['Россия'])['reason'] == 'source_cooldown_exhausted'
    assert 'Временное ограничение' in research.provider_status('tavily')['message']
    status = research.store.get_setting('search.tavily_status')
    research.store.set_setting('search.tavily_status', {**status, 'retry_until': time.time() - 1})
    monkeypatch.setattr(research.secrets, 'get',
                        lambda name, default='': 'replacement-key' if name == 'tavily_key' else default)

    assert 'tavily' in research.configured_sources('market')
    assert research.research_market(['Казахстан'])['reason'] == 'source_cooldown_exhausted'
    assert request.call_count == 2
    assert request.call_args.args == ('GET', 'https://api.tavily.com/usage')
    assert request.call_args.kwargs['headers']['Authorization'] == 'Bearer replacement-key'


def test_tavily_ineligible_plan_is_rechecked_after_proof_expiry(research):
    proof = research.store.get_setting('search.tavily_free_access')
    proof.update(allowed=False, remaining=None, checked_at=time.time())
    research.store.set_setting('search.tavily_free_access', proof)
    assert 'tavily' not in research.configured_sources('companies')
    proof['checked_at'] -= 601
    research.store.set_setting('search.tavily_free_access', proof)
    assert 'tavily' in research.configured_sources('companies')


@pytest.mark.parametrize('status, reason, marker, should_retry', [
    ('Временное ограничение', 'Ограничение запросов', {}, True),
    ('Недоступен', 'Сервер временно недоступен. Найденное сохранено; используем другие источники.', {}, True),
    ('Недоступен', 'Источник временно недоступен или не прошёл проверку TLS.', {}, True),
    ('Недоступен', 'Доступ запрещён. Проверьте права ключа и ограничения сервиса.', {}, False),
    ('Временное ограничение', 'Ограничение запросов', {'retry_access': False}, False),
])
def test_saved_legacy_tavily_failure_retries_only_identifiable_transient_checks(
        research, monkeypatch, status, reason, marker, should_retry):
    old_proof = research.store.get_setting('search.tavily_free_access')
    research.store.set_setting('search.tavily_free_access', {})
    saved_status = {'status': status, 'message': reason, 'checked_at': 'previous-version',
                    'key_hash': old_proof['key_hash'], 'access_verification': True,
                    'retry_until': time.time() + 60, **marker}
    research.store.set_setting('search.tavily_status', saved_status)
    account = {'account': {'current_plan': 'Researcher', 'plan_limit': 100, 'plan_usage': 0,
                           'paygo_limit': 0, 'paygo_usage': 0}, 'key': {'limit': 100, 'usage': 0}}
    request = Mock(return_value=account)
    search = Mock(return_value={'results': []})
    monkeypatch.setattr(research_module, 'json_http', request)
    monkeypatch.setattr(research_module, 'CATEGORIES', {'Напитки': ['кофе']})
    monkeypatch.setattr(research, '_json', search)

    assert ('tavily' in research.configured_sources('market')) == should_retry
    if should_retry:
        assert research.research_market(['Россия'])['reason'] == 'source_cooldown_exhausted'
    else:
        with pytest.raises(NoSourcesError):
            research.research_market(['Россия'])
    request.assert_not_called()
    search.assert_not_called()
    research.store.set_setting('search.tavily_status', {**saved_status, 'retry_until': time.time() - 1})
    research.store.execute("UPDATE job_queue SET payload=json_remove(payload,'$.ready_at','$.lane_ready_at')")

    if should_retry:
        assert research.research_market(['Россия'])['successful_sources'] == []
        assert request.call_args.args == ('GET', 'https://api.tavily.com/usage')
        assert search.call_args.args[:2] == ('POST', 'https://api.tavily.com/search')
    else:
        with pytest.raises(NoSourcesError):
            research.research_market(['Россия'])
        request.assert_not_called()
        search.assert_not_called()
