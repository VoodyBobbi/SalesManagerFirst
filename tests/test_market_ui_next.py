"""Market controls expose durable business results, not provider diagnostics."""
import json
import threading

import pytest
from PySide6.QtWidgets import QLabel, QPushButton

from test_ui_workflow import window, MemorySecrets
from sales_manager.research import reporting
from sales_manager.storage import Store, now
from sales_manager.ui import app


def saved_market(window, monkeypatch, status='complete', count=4, pending=False):
    window.countries = ['Россия']
    rows = [dict(id=i + 1, name='Товар ' + str(i + 1), basis='Подтверждённая публикация',
                 source_ids=[i + 1], publishers=['publisher.test'], count=1, demand_percent=None) for i in range(count)]
    ranking = lambda *args, **kwargs: dict(rows=rows, preliminary=True, caption='По данным публикаций')
    monkeypatch.setattr(reporting, 'market_ranking', ranking)
    monkeypatch.setattr(app, 'market_ranking', ranking)
    run_id = window.store.execute('INSERT INTO job_runs(kind,status,countries,created_at,updated_at,message) VALUES(?,?,?,?,?,?)',
                                  ('market', status, json.dumps(window.countries, ensure_ascii=False), now(), now(),
                                   'WEB: HTTP 429; GDELT временное ограничение; ответ не получен'))
    for name in ('rss', 'gdelt'):
        window.store.execute('INSERT INTO job_source_responses(run_id,provider,first_success_at) VALUES(?,?,?)',
                              (run_id, name, now()))
    if pending:
        window.store.execute('INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,?)',
                              (run_id, 'remaining', '{}', 'pending'))
    return run_id


def test_market_has_no_import_button_and_keeps_three_tabs(window):
    assert not any(button.text() == 'Статистика импорта'
                   for button in window.tabs.widget(0).findChildren(QPushButton))
    assert [window.tabs.tabText(i) for i in range(3)] == ['Рынок', 'Компании', 'Настройки']


def test_changing_country_set_clears_and_ignores_an_inflight_market_result(window, monkeypatch, qtbot):
    window.countries = ['Россия', 'Казахстан']
    window.refresh_market()
    qtbot.waitUntil(lambda: not window.workers)
    entered = threading.Event()
    released = threading.Event()
    saved_market(window, monkeypatch, count=1)
    window.countries = ['Россия', 'Казахстан']
    previous = app.market_ranking(window.store, window.countries)
    window._show_market(previous)
    window._market_loaded_countries = tuple(window.countries)

    def research(countries, emit, cancel):
        entered.set()
        assert released.wait(3)
        assert cancel.is_set()
        return {'status': 'complete', 'ranking': previous}

    class CountrySelection:
        def __init__(self, *args):
            pass

        def exec(self):
            return True

        def selected(self):
            return ['Россия']

    monkeypatch.setattr(window.research, 'research_market', research, raising=False)
    monkeypatch.setattr(app, 'CountriesDialog', CountrySelection)
    monkeypatch.setattr(app, 'market_ranking', lambda *args, **kwargs: {**previous, 'rows': []})
    window.start_research('market')
    qtbot.waitUntil(entered.is_set)
    window.choose_countries()
    assert window.market_table.rowCount() == 0
    released.set()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.market_table.rowCount() == 0
    assert window.store.one("SELECT COUNT(*) n FROM job_runs WHERE kind='market'")['n'] == 1


def test_bottom_status_bar_stays_hidden_and_legacy_progress_bar_is_removed(window, qtbot):
    window.statusBar().showMessage('Телефон скопирован.')
    qtbot.waitUntil(lambda: window.action_notice.text() == 'Телефон скопирован.')
    assert window.statusBar().isHidden()
    assert not hasattr(window, 'busy_indicator')


@pytest.mark.parametrize('status,count,pending,prefix', [
    ('complete', 10, False, 'Поиск завершён.'),
    ('complete', 4, False, 'Поиск завершён.'),
    ('complete_partial', 4, False, 'Поиск завершён.'),
    ('paused', 4, True, 'Поиск приостановлен.'),
    ('complete', 4, True, 'Работа прервана.'),
    ('failed', 4, True, 'Поиск приостановлен.'),
])
def test_restored_market_summary_is_short_and_uses_real_saved_source_count(window, monkeypatch, qtbot, status, count, pending, prefix):
    run_id = saved_market(window, monkeypatch, status, count, pending)
    window.store.execute("UPDATE job_queue SET payload=? WHERE run_id=?", ('{"ready_at":9999999999}', run_id))
    monkeypatch.setattr(window.research, 'resume_market',
                        lambda run_id, *_: {'run_id': run_id, 'status': status}, raising=False)
    window.start_research('market', run_id=run_id)
    qtbot.waitUntil(lambda: not window.workers)
    window.refresh_market()
    qtbot.waitUntil(lambda: not window.workers)
    text = window.market_research_notice.text()
    assert text.startswith(prefix)
    if not pending:
        assert ('Найдено товаров: ' + str(count)) in text
        assert 'Источников подтверждения: 1' in text
    for technical in ('HTTP', 'WEB:', 'GDELT', '429', 'ответ не получен'):
        assert technical not in text
    assert not window.market_research_notice.isHidden()
    assert 'Продолжите исследование' not in text


def test_research_done_uses_database_summary_over_raw_error_message(window, monkeypatch):
    run_id = saved_market(window, monkeypatch, 'complete', 4)
    window.research_kind = 'market'
    window.guide('Прежнее сообщение')
    window.research_done({'run_id': run_id, 'status': 'complete', 'message': 'GDELT: HTTP 429; WEB недоступен'})
    assert window.market_research_notice.text().startswith('Поиск завершён.')
    assert 'GDELT' not in window.market_research_notice.text()
    assert window.action_row.isHidden()
    assert window.statusBar().isHidden()


def test_market_history_does_not_populate_a_reopened_window(window, monkeypatch, qtbot):
    saved_market(window, monkeypatch, 'paused', 4, pending=True)
    window.store.set_setting('research.countries', window.countries)
    window.restore_research_notices()
    assert window.market_research_notice.isHidden()
    assert window.busy_overlay.isHidden()
    reopened = app.Window(store=Store(window.store.path), secrets=MemorySecrets())
    reopened.timer.stop()
    reopened.startup_mail_timer.stop()
    qtbot.addWidget(reopened)
    assert reopened.market_research_notice.isHidden()
    assert reopened.busy_overlay.isHidden()
    assert reopened.market_table.rowCount() == 0
    assert reopened.statusBar().isHidden()


def test_long_source_recovery_refreshes_current_ranking_without_blocking_navigation(window, monkeypatch, qtbot):
    run_id = saved_market(window, monkeypatch, 'complete_partial', 4)
    window.store.execute("UPDATE job_runs SET reason='source_cooldown' WHERE id=?", (run_id,))
    window.store.execute("INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,'deferred')",
                         (run_id, 'later_query', '{"ready_at":9999999999}'))
    window.store.set_setting('research.countries', window.countries)
    monkeypatch.setattr(window.research, 'research_market', lambda countries, *_: {
        'run_id': run_id, 'status': 'complete_partial', 'ranking': app.market_ranking(window.store, countries)},
                        raising=False)
    window.start_market()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.market_table.rowCount() == 4
    assert window.market_research_notice.text().startswith('Поиск приостановлен.')
    assert window._recovery_run()[0]['id'] == run_id
    entered, finish = threading.Event(), threading.Event()

    def resume(saved, countries, emit, cancel):
        assert saved == run_id and countries == ['Россия']
        entered.set()
        assert finish.wait(3)
        window.store.execute("UPDATE job_queue SET status='done' WHERE run_id=?", (run_id,))
        window.store.execute("UPDATE job_runs SET status='complete',reason='' WHERE id=?", (run_id,))
        return {'run_id': run_id, 'status': 'complete', 'message': 'Поиск завершён.',
                'ranking': app.market_ranking(window.store, countries)}

    monkeypatch.setattr(window.research, 'resume_market', resume, raising=False)
    window.store.execute("UPDATE job_queue SET payload='{}' WHERE run_id=?", (run_id,))
    window.recover_research()
    try:
        qtbot.waitUntil(entered.is_set)
        assert window.busy_overlay.isVisible() and window.busy_overlay.message.text() == 'Идёт поиск…'
        assert window.country_button.isEnabled() and window.market_table.rowCount() == 4
    finally:
        finish.set()
        qtbot.waitUntil(lambda: not window.workers)
        window.recovery_timer.stop()


def test_paused_manual_url_does_not_intercept_regular_company_search(window, monkeypatch):
    product = window.store.ensure_product('Кофе')
    window.open_product(product['id'])
    manual_id = window.store.execute('INSERT INTO job_runs(kind,product_id,status,countries,created_at,updated_at) VALUES(?,?,?,?,?,?)',
        ('manual:website', product['id'], 'paused', json.dumps(window.countries, ensure_ascii=False), now(), now()))
    calls = []
    monkeypatch.setattr(window, 'start_research', lambda *args, **kwargs: calls.append((args, kwargs)))
    window.start_companies()
    assert calls == [(('companies',), {'run_id': None, 'manual_resume': False})]
    assert window.store.one('SELECT status FROM job_runs WHERE id=?', (manual_id,))['status'] == 'paused'


def test_regular_company_search_resumes_its_own_run_even_with_newer_manual_pause(window, monkeypatch):
    product = window.store.ensure_product('Кофе')
    window.open_product(product['id'])
    ids = []
    for kind in ('companies', 'manual:website'):
        ids.append(window.store.execute('INSERT INTO job_runs(kind,product_id,status,countries,created_at,updated_at) VALUES(?,?,?,?,?,?)',
            (kind, product['id'], 'paused', json.dumps(window.countries, ensure_ascii=False), now(), now())))
    calls = []
    monkeypatch.setattr(window, 'start_research', lambda *args, **kwargs: calls.append((args, kwargs)))
    window.start_companies()
    assert calls == [(('companies',), {'run_id': ids[0], 'manual_resume': False})]


@pytest.mark.parametrize('name', ['tavily', 'serper', 'exa', 'firecrawl', 'jina'])
def test_keyed_provider_controls_match_billing_policy(window, name):
    window.source_keys[name].setText('unverified-test-key')
    window.update_search_usage()
    assert window.source_checks[name].isEnabled()
    assert not window.source_keys[name].isReadOnly()
    assert window.source_status[name].text().startswith('Не работает')
    assert 'бесплатного' in window.source_checks[name].toolTip()


def test_market_progress_does_not_expose_transport_messages(window, monkeypatch, qtbot):
    started, finish = threading.Event(), threading.Event()

    def search(countries, emit, cancel):
        started.set()
        emit('WEB: HTTP 429 GDELT недоступен')
        finish.wait(3)
        return {'status': 'complete', 'message': 'Поиск завершён частично. Найдено товаров: 0 из 10. Использовано источников: 0/8.'}

    monkeypatch.setattr(window.research, 'research_market', search, raising=False)
    window.start_market()
    try:
        qtbot.waitUntil(started.is_set, timeout=2000)
        assert window.busy_overlay.isVisible()
        assert window.busy_overlay.message.text() == 'Идёт поиск…'
        assert window.statusBar().isHidden()
        texts = [label.text() for label in window.tabs.widget(0).findChildren(QLabel)]
        texts.append(window.action_notice.text())
        assert not any('HTTP 429' in text or 'WEB:' in text for text in texts)
    finally:
        finish.set()
        qtbot.waitUntil(lambda: not window.workers, timeout=5000)


def test_market_progress_coalesces_partial_ranking_reads(window, monkeypatch, qtbot):
    finish = threading.Event()
    ranking_reads = []

    def search(countries, emit, cancel):
        for index in range(3):
            message = {'message': f'Получено подтверждений: {index + 1}', 'refresh': True}
            emit('market-progress:' + json.dumps(message))
        assert finish.wait(5)
        return {'status': 'complete', 'message': 'Поиск завершён.'}

    def ranking(*args, **kwargs):
        ranking_reads.append(True)
        return {'rows': [], 'preliminary': True}

    monkeypatch.setattr(window.research, 'research_market', search, raising=False)
    monkeypatch.setattr(app, 'market_ranking', ranking)
    window.market_update_timer.setInterval(50)
    window.start_market()
    try:
        qtbot.waitUntil(lambda: window.market_research_notice.text() == 'Получено подтверждений: 3')
        qtbot.waitUntil(lambda: ranking_reads == [True] and not window._market_loading)
        assert window.market_research_notice.text() == 'Получено подтверждений: 3'
        assert not window.market_update_timer.isActive()
    finally:
        finish.set()
    qtbot.waitUntil(lambda: not window.workers)
    assert ranking_reads == [True]



def test_cancelled_company_search_can_be_started_again(window, monkeypatch):
    product = window.store.ensure_product('Кофе')
    window.open_product(product['id'])
    run_id = window.store.execute(
        'INSERT INTO job_runs(kind,product_id,status,reason,countries,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
        ('companies', product['id'], 'interrupted', 'user', json.dumps(window.countries, ensure_ascii=False), now(), now()))
    calls = []
    monkeypatch.setattr(window, 'start_research', lambda *args, **kwargs: calls.append((args, kwargs)))
    window.start_companies()
    assert calls == [(('companies',), {'run_id': None, 'manual_resume': False})]
    assert window.store.one('SELECT reason FROM job_runs WHERE id=?', (run_id,))['reason'] == 'user'
