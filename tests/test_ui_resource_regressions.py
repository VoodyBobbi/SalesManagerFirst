"""Worker ownership, explicit recipient choice and inexpensive product editing."""
import sqlite3
import threading

import pytest

from test_ui_workflow import window, company, offer
from sales_manager.ui.dialogs import OfferDialog
from sales_manager.ui import app
from sales_manager.storage import now


@pytest.mark.parametrize('fail', [False, True])
def test_worker_releases_its_connection_before_reporting_completion(window, qtbot, fail):
    window.pool.setMaxThreadCount(1)
    main_connection = window.store.db
    opened = []

    def operation(emit):
        opened.append((threading.get_ident(), window.store.db))
        window.store.set_setting('worker.saved', True)
        if fail:
            raise ValueError('Synthetic failure')
        return 'ok'

    window.submit(operation, failed=lambda message: None)
    qtbot.waitUntil(lambda: not window.workers and window.pool.activeThreadCount() == 0)
    assert window.store.db is main_connection
    assert window.store.get_setting('worker.saved') is True
    assert opened[0][0] != threading.get_ident()
    checked = []

    def probe(emit):
        assert threading.get_ident() == opened[0][0]
        assert not hasattr(window.store._local, 'connection')
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            opened[0][1].execute('SELECT 1')
        assert window.store.db is not opened[0][1]
        checked.append(True)

    window.submit(probe)
    qtbot.waitUntil(lambda: not window.workers and window.pool.activeThreadCount() == 0)
    assert checked == [True]


def test_market_loads_off_thread_and_coalesces_country_changes(window, monkeypatch, qtbot):
    from sales_manager.ui import app

    started, release = threading.Event(), threading.Event()
    calls = []
    gui = threading.get_ident()

    def ranking(store, countries):
        calls.append((threading.get_ident(), countries))
        if len(calls) == 2:
            started.set()
            assert release.wait(4)
        return {'rows': [{'id': 1, 'name': countries[0]}], 'preliminary': True}

    monkeypatch.setattr(app, 'market_ranking', ranking)
    window.countries = ['Россия']
    window._market_started_scope = tuple(window.countries)
    window.refresh_market()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.market_table.item(0, 0).text() == 'Россия'
    window.refresh_market()
    try:
        qtbot.waitUntil(started.is_set)
        window.research_cancel = threading.Event()
        window.research_kind = 'market'
        window.countries = ['Казахстан']
        window.refresh_market()
        assert window.market_table.rowCount() == 0
        assert window.market_rows == []
        assert len(calls) == 2
    finally:
        window.research_cancel = None
        release.set()
        qtbot.waitUntil(lambda: not window.workers)
    assert [countries for _, countries in calls] == [['Россия'], ['Россия']]
    assert all(ident != gui for ident, _ in calls)
    assert window.market_table.rowCount() == 0


def test_budget_and_autorun_controls_are_persisted(window):
    window.ai_limit.setValue(35000)
    assert window.save_settings()
    assert window.store.get_setting('ai.token_limit') == 35000
    assert not hasattr(window, 'auto_recovery')
    assert not window._session_research_runs
    assert not window.recovery_timer.isActive()
    assert window.ai_budget_status.isHidden()


def test_saved_research_is_not_started_without_a_user_action(window, monkeypatch):
    run_id = window.store.execute(
        'INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)',
        ('market', 'interrupted', '["Россия"]', now(), now()))
    window.store.execute('INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,?)',
                         (run_id, 'saved', '{}', 'pending'))
    calls = []
    monkeypatch.setattr(window.research, 'resume_market',
                        lambda *args: calls.append(args) or {'status': 'complete'}, raising=False)
    assert not window.schedule_recovery()
    window.recover_research()
    assert calls == []
    assert not window.recovery_timer.isActive()


def test_rejected_ai_generation_has_editable_draft_after_one_call(window, monkeypatch, qtbot):
    from unittest.mock import Mock

    product_id = window.store.ensure_product('Кофе')['id']
    company_id = company(window.store, product_id)
    window.open_product(product_id)
    window.giga_key.setText('test-key')
    assert window.save_settings()
    qtbot.waitUntil(lambda: not window._credential_saving)
    generate = Mock(side_effect=ValueError('Неподтверждённые цифры'))
    monkeypatch.setattr(window.ai, 'generate_offer', generate, raising=False)
    draft = OfferDialog(window, company_id)
    qtbot.addWidget(draft)
    qtbot.waitUntil(lambda: not window.workers)
    assert generate.call_count == 1
    assert draft.save_button.isEnabled()
    assert 'Неподтверждённые цифры' in draft.notice.text()
    draft.subject.setText('Тема')
    draft.body.setPlainText('Проверенный текст')
    assert draft.save()


def test_search_filters_cached_company_rows_and_keeps_actions_on_the_correct_row(window, monkeypatch, qtbot):
    product = window.store.ensure_product('Картон')['id']
    first = company(window.store, product, name='Альфа', email='info@first.ru')
    second = company(window.store, product, name='Бета', email='info@second.ru')
    window.open_product(product)
    queries = []
    window.store.db.set_trace_callback(queries.append)
    selected = []

    class CompanyCard:
        def __init__(self, _store, _product, company_id, _parent):
            selected.append(company_id)

        def exec(self):
            pass

    monkeypatch.setattr(app, 'CompanyDialog', CompanyCard)
    first_widget = window.company_table.cellWidget(0, 0)
    try:
        for value in ('sec', 'second', 'info@second.ru'):
            window.company_search.setText(value)
        assert [row['id'] for row in window.company_rows] == [first, second]
        qtbot.waitUntil(lambda: [row['id'] for row in window.company_rows] == [second])
        assert not queries
        assert window.company_table.isRowHidden(0)
        assert window.company_table.cellWidget(0, 0) is first_widget
        window.company_details(1, 0)
        assert selected == [second]
    finally:
        window.store.db.set_trace_callback(None)


def test_search_preflight_uses_loaded_credential_snapshot(window, monkeypatch):
    from sales_manager.research.service import ResearchService

    window.research = ResearchService(window.store, window.secrets)
    for name in window.source_status:
        window.store.set_setting(f'search.{name}_enabled', False)
    window.store.set_setting('search.tavily_enabled', True)

    def unexpected_read(*args):
        raise AssertionError('The UI thread opened protected credentials')

    monkeypatch.setattr(window.secrets, 'get', unexpected_read)
    window.start_market()
    assert 'Нет доступных источников поиска' in window.action_notice.text()
    assert not window.workers


def test_cancel_offer_restores_edits_and_ignores_late_completion(window, monkeypatch, qtbot):
    from sales_manager.ui import dialogs

    product = window.store.ensure_product('Картон')['id']
    company_id = company(window.store, product)
    window.open_product(product)
    draft = OfferDialog(window, company_id)
    qtbot.addWidget(draft)
    draft.show()
    draft.subject.setText('Правки пользователя')
    started, release = threading.Event(), threading.Event()

    def generate(_product, _company, *, force, cancel):
        assert force
        started.set()
        assert release.wait(5)
        assert cancel.is_set()
        return {**draft.offer, 'subject': 'Устаревший результат'}

    monkeypatch.setattr(dialogs, 'confirm', lambda *args: True)
    monkeypatch.setattr(window.ai, 'generate_offer', generate, raising=False)
    draft.regenerate.click()
    try:
        qtbot.waitUntil(started.is_set)
        window.busy_overlay.cancel_button.click()
        assert draft.save_button.isEnabled() and draft.subject.isEnabled()
        assert 'отменена' in draft.notice.text()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.workers)
    assert draft.subject.text() == 'Правки пользователя'


def test_manual_mail_cancel_releases_interface_and_discards_late_result(window, monkeypatch, qtbot):
    window.store.execute("INSERT INTO mail_accounts(id,email,connected) VALUES(1,'owner@gmail.com',1)")
    started, release = threading.Event(), threading.Event()
    closed = []

    def sync(cancel):
        started.set()
        assert release.wait(5)
        assert cancel.is_set()
        return 'Устаревший результат'

    monkeypatch.setattr(window.mail, 'sync', sync, raising=False)
    monkeypatch.setattr(window.mail, 'cancel_network', lambda: closed.append(True), raising=False)
    window.sync_mail(manual=True)
    try:
        qtbot.waitUntil(started.is_set)
        window.busy_overlay.cancel_button.click()
        assert window.tabs.isEnabled() and window.busy_overlay.isHidden()
        assert not window.refresh_mail_button.isEnabled() and closed == [True]
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.refresh_mail_button.isEnabled()
    assert 'Устаревший результат' not in window.statusBar().currentMessage()


def test_force_close_records_failure_without_waiting_for_sqlite(window, monkeypatch, qtbot):
    entered, release = threading.Event(), threading.Event()
    diagnostics, exit_codes = [], []

    def blocked(emit):
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(app, 'confirm', lambda *args: True)
    monkeypatch.setattr(app, 'log_exception', lambda context, error: diagnostics.append(context))
    monkeypatch.setattr(app, 'log_app_exit', exit_codes.append)
    monkeypatch.setattr(app.os, '_exit', exit_codes.append)
    window.submit(blocked, context='Изолированная операция')
    try:
        qtbot.waitUntil(entered.is_set)
        window.close()
        window._close_started -= 11
        window._finish_close()
        assert window.force_close_button.isVisible()
        window.force_close_button.click()
        assert exit_codes == [1, 1]
        assert 'Изолированная операция' in diagnostics[0]
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.isVisible())


def test_editing_new_product_does_not_write_or_rebuild_each_character(window, monkeypatch):
    pid = window.store.ensure_product('Кофе')['id']
    window.open_product(pid)
    refreshes = []
    monkeypatch.setattr(window, 'refresh_companies', lambda: refreshes.append(True))
    window.branches.lineEdit().setText('Н')
    assert window.product_id is None
    before = window.store.db.total_changes
    for text in ['Но', 'Ноу', 'Ноут', 'Ноутб', 'Ноутбу', 'Ноутбук']:
        window.branches.lineEdit().setText(text)
    assert window.store.db.total_changes == before
    assert refreshes == [True]
    new_id = window.add_product()
    assert new_id != pid and window.product_id == new_id
    assert window.store.get_setting('product.active') == new_id
    assert window.store.one('SELECT COUNT(*) n FROM products')['n'] == 2


def test_invalid_product_replaces_success_notification_with_error(window):
    window.guide('Предыдущая операция завершена.', tone='success')
    window.branches.setEditText('алкоголь')

    assert window.add_product() is None
    assert window.action_notice.property('tone') == 'error'
    assert 'категория не поддерживается' in window.action_notice.text()


def test_reentering_corrected_model_keeps_existing_branch_and_companies(window):
    legacy = window.store.ensure_product('Redmi Buds 5', 'branch:redmi buds 5')
    cid = company(window.store, legacy['id'])
    window.branches.setEditText('REDMI BUDS 5')

    assert window.add_product() == legacy['id']
    assert [row['id'] for row in window.company_rows] == [cid]
    assert window.store.one('SELECT COUNT(*) n FROM products')['n'] == 1


def test_missing_saved_recipient_requires_explicit_replacement(window, qtbot):
    pid = window.store.ensure_product('Кофе')['id']
    cid = company(window.store, pid, email='sales@buyer.ru')
    oid = offer(window.store, pid, cid)
    window.store.execute("UPDATE offers SET recipient='old@buyer.ru',approved=1 WHERE id=?", (oid,))
    window.store.execute('INSERT INTO mail_accounts(id,email,connected,updated_at) VALUES(1,?,1,?)', ('owner@gmail.com', now()))
    window.open_product(pid)
    dialog = OfferDialog(window, cid)
    qtbot.addWidget(dialog)
    assert dialog.recipient_choice.count() == 1
    assert dialog.recipient == ''
    assert 'old@buyer.ru' in dialog.notice.text()
    assert 'Выберите' in dialog.notice.text()
    assert window.store.one('SELECT approved FROM offers')['approved'] == 0
    dialog.send()
    assert 'Выберите адрес' in dialog.notice.text()
    assert not window.workers
    assert window.store.query('SELECT * FROM outbound_attempts') == []
    dialog.recipient_choice.setCurrentIndex(0)
    assert dialog.recipient == 'sales@buyer.ru'
    assert 'новый получатель' in dialog.notice.text()
    assert dialog.save()
    assert window.store.one('SELECT recipient,approved FROM offers') == {'recipient': 'sales@buyer.ru', 'approved': 0}


def test_keyed_controls_explain_unavailability_without_activation_checkbox(window, monkeypatch, qtbot):
    from sales_manager.research.service import ResearchService
    window.research = ResearchService(window.store, window.secrets)
    assert not hasattr(window, 'free_confirmed')
    calls = []
    def blocked(self, name, **_):
        calls.append(name)
        return {'failed': True, 'settings': {f'search.{name}_status': {
            'status': 'Отключён: оплата не проверена', 'message': 'Бесплатный режим не подтверждён.',
            'checked_at': now()}}}
    monkeypatch.setattr(app.ResearchService, 'test_provider', blocked, raising=False)
    for name in ('serper', 'exa', 'jina'):
        assert window.source_checks[name].isEnabled()
        assert not window.source_keys[name].isReadOnly()
        window.source_keys[name].setText('synthetic-key')
        window.test_search(name)
        qtbot.waitUntil(lambda: not window.workers)
        label = window.source_status[name]
        assert 'Бесплатный' in label.text() or 'не подтверждён' in label.toolTip()
        assert label.text() != 'Работает'
    assert calls == ['serper', 'exa', 'jina']


def test_firecrawl_remains_available_without_key_and_blocked_with_one(window):
    assert window.source_checks['firecrawl'].isEnabled()
    window.source_keys['firecrawl'].setText('synthetic-key')
    assert window.source_checks['firecrawl'].isEnabled()
    assert 'бесплатного' in window.source_checks['firecrawl'].toolTip()
    window.source_keys['firecrawl'].clear()
    assert window.source_checks['firecrawl'].isEnabled()
