"""Regression cases for delivery snapshots, recovery and foreground lifetimes."""
import json
import smtplib
import threading

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QDialog
from shiboken6 import isValid

from sales_manager.core.company_listing import visible_companies
from sales_manager.mail.service import save_offer
from sales_manager.research import ResearchService
from sales_manager.storage import now
from sales_manager.ui import dialogs
from sales_manager.ui.dialogs import OfferDialog
from test_mail import Inbox, mail_case, make_reply
from test_ui_workflow import company, offer, window


def delivery(store, offer_id, status='sent'):
    store.execute('''INSERT INTO outbound_attempts
        (offer_id,idempotency_key,message_id,recipient,status,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?)''',
        (offer_id, 'audit-key', '<audit@sender.test>', 'info@buyer.ru', status, now(), now()))


def test_sent_offer_displays_saved_recipient_when_contact_disappears(window, qtbot):
    pid = window.store.ensure_product('Картон')['id']
    cid = company(window.store, pid, email='sales@buyer.ru')
    oid = offer(window.store, pid, cid)
    window.store.execute("UPDATE offers SET recipient='info@buyer.ru' WHERE id=?", (oid,))
    delivery(window.store, oid)
    window.open_product(pid)

    dialog = OfferDialog(window, cid)
    qtbot.addWidget(dialog)
    assert dialog.delivery_locked()
    assert not dialog.recipient_choice.isEnabled()
    assert dialog.recipient_choice.placeholderText() == 'info@buyer.ru'
    assert 'Письмо уже отправлено' in dialog.notice.text()


def test_saved_correspondence_stays_visible_after_contact_disappears(window):
    pid = window.store.ensure_product('Картон')['id']
    cid = company(window.store, pid, phone='')
    oid = offer(window.store, pid, cid)
    delivery(window.store, oid)
    window.store.execute("INSERT INTO mail_messages(product_id,company_id,message_id,direction,is_reply) "
                         "VALUES(?,?,?,'incoming',1)", (pid, cid, '<reply@buyer.ru>'))
    window.store.execute('DELETE FROM company_contacts WHERE company_id=?', (cid,))
    window.open_product(pid)

    row, = visible_companies(window.store, pid)
    assert row['id'] == cid and row['email'] == row['sendable_email'] == ''
    for mode in ('Отправлено', 'Ответили'):
        window.company_filter.setCurrentText(mode)
        assert [row['id'] for row in window.company_rows] == [cid]
        assert window.company_table.cellWidget(0, 5) is not None


def test_uncertain_row_opens_review_and_requires_explicit_manual_resolution(window, qtbot, monkeypatch):
    from sales_manager.mail import MailService

    pid = window.store.ensure_product('Картон')['id']
    cid = company(window.store, pid)
    oid = offer(window.store, pid, cid)
    delivery(window.store, oid, status='uncertain')
    window.mail = MailService(window.store, window.secrets)
    window.open_product(pid)
    opened = []
    monkeypatch.setattr(window, 'preview_offer', opened.append)
    window.company_table.cellWidget(0, 3).click()
    assert opened == [cid]

    dialog = OfferDialog(window, cid)
    qtbot.addWidget(dialog)
    assert not dialog.resolve_delivery.isHidden()
    assert not dialog.send_button.isEnabled()
    monkeypatch.setattr(dialogs, 'confirm', lambda *args: False)
    dialog.resolve_delivery.click()
    assert dialog.delivery_locked()
    monkeypatch.setattr(dialogs, 'confirm', lambda *args: True)
    dialog.resolve_delivery.click()
    assert dialog.resolve_delivery.isHidden()
    assert dialog.send_button.isEnabled()
    assert window.store.one('SELECT status FROM outbound_attempts') == {'status': 'failed'}


def test_regeneration_failure_leaves_existing_draft_editable(window, qtbot, monkeypatch):
    pid = window.store.ensure_product('Картон')['id']
    cid = company(window.store, pid)
    oid = offer(window.store, pid, cid)
    delivery(window.store, oid, 'failed')
    window.open_product(pid)
    dialog = OfferDialog(window, cid)
    qtbot.addWidget(dialog)
    dialog.body.setPlainText('Отредактированный текст')

    def unavailable(*args, **kwargs):
        raise RuntimeError('GigaChat временно недоступен')

    monkeypatch.setattr(dialogs, 'confirm', lambda *args: True)
    monkeypatch.setattr(window.ai, 'generate_offer', unavailable, raising=False)
    dialog.regenerate.click()
    qtbot.waitUntil(lambda: not window.workers)

    assert dialog.save_button.isEnabled() and dialog.send_button.isEnabled()
    assert dialog.body.toPlainText() == 'Отредактированный текст'
    assert dialog.save()
    assert window.store.one('SELECT status FROM outbound_attempts')['status'] == 'failed'


@pytest.mark.parametrize('status', ['sent', 'sending', 'uncertain'])
def test_sent_or_inflight_offer_cannot_be_edited_even_by_direct_save(window, qtbot, status):
    pid = window.store.ensure_product('Картон')['id']
    cid = company(window.store, pid)
    oid = offer(window.store, pid, cid)
    window.store.execute('UPDATE offers SET approved=1 WHERE id=?', (oid,))
    window.open_product(pid)
    dialog = OfferDialog(window, cid)
    qtbot.addWidget(dialog)
    # A send may finish after the dialog loaded its old draft.
    delivery(window.store, oid, status)
    dialog.set_busy(False)
    assert all(not widget.isEnabled() for widget in
               (dialog.subject, dialog.body, dialog.recipient_choice, dialog.save_button,
                dialog.send_button, dialog.regenerate))
    dialog.body.setPlainText('Замена после отправки')
    assert dialog.save() is False
    with pytest.raises(ValueError, match='отправлено'):
        save_offer(window.store, oid, 'Замена', 'Замена', 'other@buyer.ru')
    saved = window.store.one('SELECT body,approved FROM offers WHERE id=?', (oid,))
    assert saved == {'body': 'Проверенный человеком текст', 'approved': 1}


def test_successful_send_keeps_offer_controls_locked(window, qtbot, monkeypatch):
    pid = window.store.ensure_product('Картон')['id']
    cid = company(window.store, pid)
    oid = offer(window.store, pid, cid)
    window.open_product(pid)
    window.store.execute('INSERT INTO mail_accounts(id,email,connected) VALUES(1,?,1)', ('owner@sender.test',))
    window.store.execute('INSERT INTO permissions(company_id,email,basis,evidence,created_at) VALUES(?,?,?,?,?)',
                         (cid, 'info@buyer.ru', 'Согласие', 'Документ', now()))
    monkeypatch.setattr(dialogs, 'confirm', lambda *args: True)
    def send(*args, **kwargs):
        delivery(window.store, oid)
        return 'Отправлено'
    monkeypatch.setattr(window.mail, 'send_offer', send, raising=False)
    dialog = OfferDialog(window, cid)
    qtbot.addWidget(dialog)
    dialog.send()
    qtbot.waitUntil(lambda: not window.workers)
    assert not dialog.save_button.isEnabled()
    assert not dialog.regenerate.isEnabled()
    assert not dialog.subject.isEnabled()
    assert window.store.one('SELECT approved FROM offers WHERE id=?', (oid,))['approved'] == 1


def test_empty_successful_imap_search_is_not_an_error(mail_case):
    store, mail, _, _, _, _ = mail_case
    inbox = Inbox(b'')
    original = inbox.uid
    inbox.uid = lambda command, *args: ('OK', [None]) if command == 'search' else original(command, *args)
    mail._imap = lambda *args: inbox
    assert mail.sync() == 'Почта обновлена'


@pytest.mark.parametrize('header', ['Delivered-To', 'X-Original-To'])
def test_bcc_reply_accepts_display_name_in_delivery_header(mail_case, header):
    store, mail, _, oid, _, _ = mail_case
    mail.send_offer(oid)
    outgoing = store.one('SELECT * FROM mail_messages')
    message = make_reply(outgoing['message_id'])
    account = store.one('SELECT * FROM mail_accounts')
    del message['To']
    message[header] = f'Owner <{account["email"]}>'
    assert mail._match_reply(message, account)['id'] == outgoing['id']


def test_retry_updates_history_date_without_duplicating_message(mail_case, monkeypatch):
    store, mail, smtp, oid, _, _ = mail_case
    def refuse(*args, **kwargs):
        raise smtplib.SMTPRecipientsRefused({'buyer@client.ru': (550, b'refused')})
    smtp.send_message = refuse
    with pytest.raises(RuntimeError):
        mail.send_offer(oid)
    store.execute("UPDATE mail_messages SET sent_at='2000-01-01T00:00:00+00:00'")
    monkeypatch.setattr(smtp, 'send_message', lambda *args, **kwargs: {})
    assert mail.send_offer(oid) == 'Отправлено'
    rows = store.query('SELECT sent_at FROM mail_messages')
    assert len(rows) == 1 and rows[0]['sent_at'].startswith(now()[:10])


def test_rejected_automatic_candidate_can_be_found_and_reconsidered(window):
    pid = window.store.ensure_product('Картон')['id']
    cid = company(window.store, pid)
    window.store.execute("UPDATE company_fit SET status='NOT_FIT' WHERE company_id=?", (cid,))
    window.open_product(pid)
    assert window.company_rows == []
    window.company_filter.setCurrentText('Не подходят')
    assert window.company_rows == []
    from sales_manager.core.company_listing import visible_companies
    assert cid in {row['id'] for row in visible_companies(window.store, pid, include_rejected=True)}
    window.store.set_company_fit_manual(pid, cid, 'FIT', 'Проверено вручную')
    window.company_filter.setCurrentText('Все')
    assert [row['id'] for row in window.company_rows] == [cid]


def test_key_edit_burst_reads_statuses_once(window, monkeypatch, qtbot):
    calls = []
    monkeypatch.setattr(window.research, 'provider_status', lambda name: calls.append(name) or {}, raising=False)
    control = window.source_keys['tavily']
    for value in ('t', 'ta', 'tav', 'tavi', 'tavily'):
        control.setText(value)
    assert calls == []
    qtbot.waitUntil(lambda: bool(calls))
    assert len(calls) == len(window.source_status)
    assert not window.search_usage_timer.isActive()


def test_status_refresh_uses_current_fields_without_reading_saved_credentials(window, monkeypatch):
    from sales_manager.research.service import ResearchService
    window.research = ResearchService(window.store, window.secrets)
    window.source_keys['tavily'].setText('new-unverified-key')

    def unexpected_read(*args, **kwargs):
        pytest.fail('A status refresh must not read Windows credentials')

    monkeypatch.setattr(window.secrets, 'get', unexpected_read)
    window.update_search_usage()
    assert window.source_status['tavily'].text() != 'Работает'
    assert not window.search_usage_timer.isActive()


def test_empty_mail_account_does_not_block_unrelated_settings(window):
    window.store.execute("INSERT INTO mail_accounts(id,email,updated_at) VALUES(1,'','preserved')")
    window.mail_busy = True
    assert window.save_settings()
    assert window.store.one('SELECT updated_at FROM mail_accounts')['updated_at'] == 'preserved'
    window.mail_busy = False


def test_destroyed_dialog_does_not_destroy_reusable_busy_overlay(window, qtbot):
    owner = QDialog(window)
    owner.show()
    gate = threading.Event()
    window.submit(lambda emit: gate.wait(3), owner=owner, busy_message='Операция')
    overlay = window.busy_overlay
    owner.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    try:
        assert not isValid(owner)
        assert isValid(overlay) and overlay.parentWidget() is window
    finally:
        gate.set()
        qtbot.waitUntil(lambda: not window.workers)
    assert overlay.isHidden()
    overlay.start('Следующая операция', window)
    assert overlay.isVisible()
    overlay.stop()


def test_close_during_operation_explains_wait_in_visible_overlay(window, qtbot):
    gate = threading.Event()
    window.submit(lambda emit: gate.wait(3), busy_message='Долгая операция')
    try:
        window.close()
        assert window.busy_overlay.message.text() == 'Завершаем текущую операцию…'
        assert window.action_notice.text() == 'Завершаем текущую операцию…'
    finally:
        gate.set()
        qtbot.waitUntil(lambda: not window.workers)


def test_russia_search_does_not_resume_saved_belarus_research(window, monkeypatch, qtbot):
    old = window.store.execute('INSERT INTO job_runs(kind,status,countries,created_at,updated_at) VALUES(?,?,?,?,?)',
                               ('market', 'interrupted', json.dumps(['Беларусь']), now(), now()))
    window.store.execute('INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,?)',
                         (old, 'old', '{}', 'pending'))
    calls = []
    def search(countries, *_):
        calls.append(('start', countries))
        current = window.store.execute("""INSERT INTO job_runs(kind,status,countries,created_at,updated_at)
            VALUES('market','complete',?,?,?)""", (json.dumps(countries, ensure_ascii=False), now(), now()))
        return {'run_id': current, 'status': 'complete'}
    monkeypatch.setattr(window.research, 'research_market', search, raising=False)
    monkeypatch.setattr(window.research, 'resume_market',
                        lambda run_id, countries, *_: calls.append(('resume', run_id, countries)), raising=False)
    window.countries = ['Россия']
    window.start_market()
    qtbot.waitUntil(lambda: not window.workers)
    window.recover_research()
    qtbot.waitUntil(lambda: not window.workers)
    assert calls == [('start', ['Россия'])]
    assert window.countries == ['Россия']
    assert window.market_table.rowCount() == 0
    assert not window.recovery_timer.isActive()
    assert window.store.one('SELECT status FROM job_runs WHERE id=?', (old,))['status'] == 'interrupted'
    assert window.store.one('SELECT status FROM job_queue WHERE run_id=?', (old,))['status'] == 'pending'


def test_recovery_waits_and_resumes_only_the_exact_session_run(window, monkeypatch, qtbot):
    window.countries = ['Беларусь']
    signature = json.dumps(window.countries, ensure_ascii=False)
    def interrupted(task, payload, status):
        run_id = window.store.execute("""INSERT INTO job_runs(kind,status,countries,created_at,updated_at)
            VALUES('market','interrupted',?,?,?)""", (signature, now(), now()))
        window.store.execute('INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,?)',
                             (run_id, task, payload, status))
        return run_id

    calls = []
    def search(countries, *_):
        assert countries == ['Беларусь']
        run_id = interrupted('current', '{"ready_at":9999999999}', 'deferred')
        return {'run_id': run_id, 'status': 'interrupted'}
    def resume(run_id, countries, *_):
        calls.append((run_id, countries))
        window.store.execute("UPDATE job_queue SET status='done' WHERE run_id=?", (run_id,))
        window.store.execute("UPDATE job_runs SET status='complete' WHERE id=?", (run_id,))
        return {'run_id': run_id, 'status': 'complete'}
    monkeypatch.setattr(window.research, 'research_market', search, raising=False)
    monkeypatch.setattr(window.research, 'resume_market', resume, raising=False)
    window.start_market()
    qtbot.waitUntil(lambda: not window.workers)
    current = window.store.one("SELECT run_id FROM job_queue WHERE task_key='current'")['run_id']
    unrelated = interrupted('unrelated', '{}', 'pending')

    window.recover_research()
    assert calls == []
    assert window.recovery_timer.isActive()
    window.store.execute("UPDATE job_queue SET payload='{}' WHERE run_id=?", (current,))
    window.recover_research()
    qtbot.waitUntil(lambda: not window.workers)
    assert calls == [(current, ['Беларусь'])]
    assert not window.recovery_timer.isActive()
    assert window.store.one('SELECT status FROM job_runs WHERE id=?', (current,))['status'] == 'complete'
    assert window.store.one('SELECT status FROM job_runs WHERE id=?', (unrelated,))['status'] == 'interrupted'
    window.restore_research_notices()
    assert window.busy_overlay.isHidden()
    assert window.market_research_notice.text().startswith('Поиск завершён.')


def test_recovery_ignores_expired_source_work_but_keeps_interrupted_pages(window, monkeypatch, qtbot):
    history = '2020-01-15T12:00:00+00:00'
    scope = json.dumps(window.countries, ensure_ascii=False)
    old = window.store.execute("""INSERT INTO job_runs(kind,status,reason,countries,created_at,updated_at)
        VALUES('market','paused','cooldown',?,?,?)""", (scope, history, now()))
    window.store.execute("INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,'deferred')",
                         (old, 'old', '{"phase":"search","provider":"gdelt"}'))
    assert window._recovery_run() is None

    current = window.store.execute("""INSERT INTO job_runs(kind,status,reason,countries,created_at,updated_at)
        VALUES('market','interrupted','interrupted',?,?,?)""", (scope, now(), now()))
    window.store.execute("INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,?,?,'deferred')",
                         (current, 'page', '{"phase":"market_page","ready_at":9999999999}'))
    assert window._recovery_run() is None
    monkeypatch.setattr(window.research, 'resume_market',
                        lambda run_id, *_: {'run_id': run_id, 'status': 'interrupted'}, raising=False)
    window.start_research('market', run_id=current)
    qtbot.waitUntil(lambda: not window.workers)
    assert window._recovery_run()[0]['id'] == current


def test_worker_failure_after_creating_run_keeps_exact_recovery_id(window, monkeypatch, qtbot):
    service = ResearchService(window.store, window.secrets)

    def search(countries, emit, cancel):
        task = {'phase': 'search', 'provider': 'rss', 'query': 'market',
                'country': countries[0], 'market': True, 'ready_at': 9999999999}
        return service._run('market', None, countries, [task], {}, emit, cancel)

    def fail_after_assigning_run():
        raise RuntimeError('Test failure after saving the research queue')

    monkeypatch.setattr(service, 'source_access_report', fail_after_assigning_run)
    monkeypatch.setattr(window.research, 'research_market', search, raising=False)
    monkeypatch.setattr(window.research, 'resume_market', service.resume_market, raising=False)
    window.start_market()
    qtbot.waitUntil(lambda: not window.workers)
    run_id = window.store.one("SELECT id FROM job_runs WHERE kind='market'")['id']
    assert window._market_run_id == run_id
    assert window._recovery_run()[0]['id'] == run_id
    assert window.recovery_timer.isActive()
