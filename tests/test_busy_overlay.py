"""Foreground activity stays centered, responsive and safe for dialog actions."""
import json
import threading
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog

from test_ui_workflow import window
from sales_manager.storage import now


@pytest.mark.parametrize('fail', [False, True])
def test_busy_card_lifecycle_geometry_stage_and_failure(window, qtbot, fail):
    gate = threading.Event()
    def operation(emit):
        emit('Изучаем сайты и собираем контакты')
        gate.wait(3)
        if fail:
            raise ValueError('Источник недоступен. Повторите позднее.')
        return {'status': 'complete'}
    errors = []
    window.submit(operation, failed=errors.append, busy_message='Ищем компании, которым может подойти товар')
    overlay = window.busy_overlay
    try:
        qtbot.waitUntil(lambda: overlay.message.text() == 'Изучаем сайты и собираем контакты')
        assert overlay.isVisible() and not window.tabs.isEnabled()
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert .22 < overlay.width() * overlay.height() / (window.width() * window.height()) < .28
        center = window.mapToGlobal(window.rect().center())
        assert (overlay.geometry().center() - center).manhattanLength() <= 2
        first = overlay.spinner.step
        qtbot.waitUntil(lambda: overlay.spinner.step != first)
        window.resize(1100, 720)
        qtbot.waitUntil(lambda: overlay.width() == round(window.width() * .52))
        center = window.mapToGlobal(window.rect().center())
        assert (overlay.geometry().center() - center).manhattanLength() <= 2
    finally:
        gate.set()
        qtbot.waitUntil(lambda: not window.workers)
    assert overlay.isHidden() and not overlay.spinner.timer.isActive()
    assert window.tabs.isEnabled()
    assert bool(errors) is fail


def test_busy_card_blocks_modal_dialog_actions_and_releases_owner(window, qtbot):
    owner = QDialog(window)
    qtbot.addWidget(owner)
    owner.show()
    gate = threading.Event()
    calls = []
    window.submit(lambda emit: gate.wait(3), owner=owner, busy_message='Отправляем письмо')
    try:
        assert window.busy_overlay.parentWidget() is window
        assert window.busy_overlay.windowHandle().transientParent() is owner.windowHandle()
        assert not owner.isEnabled()
        assert window.submit(lambda emit: calls.append(True), busy_message='Отправляем письмо') is None
    finally:
        gate.set()
        qtbot.waitUntil(lambda: not window.workers)
    assert owner.isEnabled() and calls == []
    assert window.busy_overlay.parentWidget() is window
    owner.close()


def test_worker_keeps_result_when_connection_cleanup_fails(window, qtbot, monkeypatch):
    def cleanup():
        raise OSError('Закрытие тестового соединения')

    result, errors = [], []
    monkeypatch.setattr(window.store, 'close', cleanup)
    window.submit(lambda emit: {'saved': True}, result.append, failed=errors.append)
    qtbot.waitUntil(lambda: not window.workers)
    assert result == [{'saved': True}] and errors == []
    monkeypatch.undo()


def test_refused_generation_leaves_offer_and_company_dialog_editable(window, qtbot, monkeypatch):
    from sales_manager.ui import dialogs
    from test_ui_workflow import company, offer

    product_id = window.store.ensure_product('Кофе')['id']
    company_id = company(window.store, product_id)
    window.open_product(product_id)
    offer(window.store, product_id, company_id, 'Сохранённый черновик')
    window.secrets.set('gigachat_key', 'test-key')
    draft = dialogs.OfferDialog(window, company_id)
    qtbot.addWidget(draft)
    window.store.execute("UPDATE company_fit SET status='INSUFFICIENT_EVIDENCE' WHERE company_id=?", (company_id,))
    card = dialogs.CompanyDialog(window.store, product_id, company_id, window)
    qtbot.addWidget(card)

    monkeypatch.setattr(dialogs, 'confirm', lambda *_: True)
    monkeypatch.setattr(window, '_foreground_worker', object())
    draft.regenerate_offer()
    card.fit_assess.click()

    assert draft.subject.isEnabled() and draft.body.isEnabled()
    assert draft.body.toPlainText() == 'Сохранённый черновик'
    assert all(control.isEnabled() for control in (card.fit_assess, card.fit_save, card.fit_status, card.fit_reason))
    assert not window.workers


def test_refused_source_probe_releases_its_button(window, monkeypatch):
    monkeypatch.setattr(window, 'submit', lambda *_args, **_kwargs: None)
    window.source_checks['gdelt'].click()
    assert window.source_checks['gdelt'].isEnabled() and window.source_checks['rss'].isEnabled()
    assert window.source_status['gdelt'].text() == 'Не удалось запустить проверку.'
    assert not window.store.get_setting('search.gdelt_status')
    assert not window._source_probes and window.tabs.isEnabled()


def test_mail_review_uses_worker_and_refreshes_after_partial_processing(window, qtbot, monkeypatch):
    gui_thread = threading.get_ident()
    entered, release = threading.Event(), threading.Event()
    updates = []

    def resolve(message_id, confirmed):
        assert threading.get_ident() != gui_thread
        entered.set()
        assert release.wait(3)
        if message_id == 2:
            raise ValueError('Ответ уже проверен')
        updates.append((message_id, confirmed))

    refreshed = []
    monkeypatch.setattr(window, 'refresh_companies', lambda: refreshed.append(list(updates)))
    window.mail_busy = True
    window._save_mail_review([(1, True), (2, False), (3, True)], resolve, 'Подтверждение ответов')
    try:
        qtbot.waitUntil(entered.is_set)
        assert window.mail_review_pending and window.tabs.isEnabled()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.mail_review_pending)
    assert refreshed == [[(1, True), (3, True)]]
    window.mail_busy = False


def test_background_mail_is_silent_and_does_not_show_busy_card(window, monkeypatch, qtbot):
    window.store.execute('INSERT INTO mail_accounts(id,email,connected,updated_at) VALUES(1,?,1,?)', ('owner@example.org', now()))
    gate = threading.Event()
    def sync(cancel):
        gate.wait(3)
        return 'Техническая фоновая проверка завершена'
    monkeypatch.setattr(window.mail, 'sync', sync, raising=False)
    window.sync_mail()
    try:
        assert window.busy_overlay.isHidden()
        assert window.tabs.isEnabled()
    finally:
        gate.set()
        qtbot.waitUntil(lambda: not window.workers)
    assert window.action_row.isHidden()
    assert window.mail_busy is False


def test_company_summary_uses_saved_count_and_source_totals(window):
    window.research_kind = 'companies'
    window.research_done({'status': 'complete', 'count': 7, 'reason': 'sources_exhausted',
                          'sources_used': 3, 'sources_total': 12,
                          'message': 'HTTP 429: raw transport detail'})
    assert window.company_research_notice.text() == ('Поиск завершён. Доступные источники исчерпаны. '
                                                     'Найдено компаний: 7. Данные получены из 3 источников.')
    assert window.action_row.isHidden()


def test_configured_sources_in_cooldown_reach_scheduler_and_exhausted_summary(window, monkeypatch, qtbot):
    monkeypatch.setattr(window.research, 'available_sources', lambda kind: [], raising=False)
    monkeypatch.setattr(window.research, 'configured_sources', lambda kind, **_: ['rss'], raising=False)
    monkeypatch.setattr(window.research, 'research_market', lambda *args: {
        'status': 'complete', 'message': 'Поиск завершён. Доступные источники исчерпаны. Найдено товаров: 0.'}, raising=False)
    window.start_market()
    qtbot.waitUntil(lambda: not window.workers)
    assert 'Доступные источники исчерпаны' in window.market_research_notice.text()
    assert window.busy_overlay.isHidden()


@pytest.mark.parametrize('kind,tab', [('market', 0), ('companies', 1)])
def test_pause_from_current_session_can_be_cancelled_on_its_tab(window, kind, tab, monkeypatch, qtbot):
    pid = window.store.ensure_product('Кофе')['id'] if tab else None
    if pid:
        window.open_product(pid)
    run = window.store.execute("""INSERT INTO job_runs(kind,product_id,status,reason,countries,created_at,updated_at)
        VALUES(?,?,'complete_partial',?,?,?,?)""",
        (kind, pid, 'source_cooldown' if tab else 'discovery_limited',
         json.dumps(window.countries, ensure_ascii=False), now(), now()))
    retry_at = time.time() + 3600
    window.store.execute("INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,'waiting',?,'deferred')",
                         (run, json.dumps({'ready_at': retry_at})))
    window.restore_research_notices()
    assert window.busy_overlay.isHidden()
    if tab:
        assert 'Нажмите «Найти компании»' in window.company_research_notice.text()
        monkeypatch.setattr(window.research, 'company_recovery_at', lambda _, **kw: retry_at, raising=False)
        monkeypatch.setattr(window.research, 'resume_market', lambda *_: None, raising=False)
    else:
        assert window.market_research_notice.isHidden()
    def resume(run_id, *_):
        assert run_id == run
        return {'run_id': run_id, 'status': 'complete_partial'}
    monkeypatch.setattr(window.research, 'resume_companies' if tab else 'resume_market', resume, raising=False)
    window.start_research(kind, run_id=run)
    qtbot.waitUntil(lambda: not window.workers)
    assert window._recovery_run()[0]['ready_at'] == retry_at
    assert window.recovery_timer.isActive()
    control = window.company_cancel_followup if tab else window.market_cancel_followup
    notice = window.company_research_notice if tab else window.market_research_notice
    window.tabs.setCurrentIndex(2)
    assert window.busy_overlay.isHidden() and not control.isVisible()
    window.tabs.setCurrentIndex(tab)
    assert window.busy_overlay.isHidden() and window.country_button.isEnabled()
    assert not window.busy_overlay.spinner.timer.isActive()
    assert control.isVisible() and control.isEnabled() and 'автоматически' in notice.text()
    assert (window.company_start if tab else window.market_start).isEnabled()
    if tab:
        assert window.company_empty.isHidden()
    control.click()
    assert window.busy_overlay.isHidden()
    assert control.isHidden() and not window.recovery_timer.isActive()
    assert window.store.one('SELECT reason FROM job_runs WHERE id=?', (run,))['reason'] == 'user'
    assert window._recovery_run() is None


def test_company_cooldown_without_executable_work_does_not_recover(window, monkeypatch):
    product_id = window.store.ensure_product('Кофе')['id']
    window.open_product(product_id)
    window.tabs.setCurrentIndex(1)
    run_id = window.store.execute("""INSERT INTO job_runs(kind,product_id,status,reason,countries,created_at,updated_at)
        VALUES('companies',?,'paused','cooldown',?,?,?)""",
        (product_id, json.dumps(window.countries, ensure_ascii=False), now(), now()))
    window.store.execute("INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,'waiting',?,'deferred')",
                         (run_id, '{"phase":"search","provider":"overpass"}'))
    window._session_research_runs[run_id] = ('companies', tuple(window.countries), product_id)
    monkeypatch.setattr(window.research, 'company_recovery_at', lambda _, **kw: None, raising=False)
    monkeypatch.setattr(window.research, 'resume_market', lambda *_: None, raising=False)
    monkeypatch.setattr(window, 'start_research', lambda *args, **kwargs: pytest.fail('Started blocked recovery'))
    window.restore_research_notices()
    assert window.busy_overlay.isHidden()
    assert not window.schedule_recovery() and not window.recovery_timer.isActive()
    window.recover_research()
    assert 'Нажмите «Найти компании»' in window.company_research_notice.text()


def test_explicitly_cancelled_run_does_not_recover(window, monkeypatch, qtbot):
    run_id = window.store.execute('INSERT INTO job_runs(kind,status,countries,created_at,updated_at,reason) VALUES(?,?,?,?,?,?)',
                                  ('market', 'interrupted', json.dumps(['Россия'], ensure_ascii=False), now(), now(), 'user'))
    window.store.execute('INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,?)', (run_id, 'unfinished', '{}', 'pending'))
    calls = []
    def recover(saved_id, countries, emit, cancel):
        calls.append((saved_id, countries))
        return {'run_id': run_id, 'status': 'interrupted'}
    monkeypatch.setattr(window.research, 'research_market',
                        lambda *_: {'run_id': run_id, 'status': 'interrupted', 'reason': 'user'}, raising=False)
    monkeypatch.setattr(window.research, 'resume_market', recover, raising=False)
    window.start_market()
    qtbot.waitUntil(lambda: not window.workers)
    window.recover_research()
    qtbot.waitUntil(lambda: not window.workers)
    window.recover_research()
    assert calls == []
    assert window.store.one('SELECT status FROM job_runs WHERE id=?', (run_id,))['status'] == 'interrupted'
    assert not hasattr(window, 'market_pause')
    assert not any('Продолж' in button.text() for button in window.findChildren(type(window.market_start)))
