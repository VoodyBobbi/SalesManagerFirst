"""Qt queue, transport and credential changes have independent lifetimes."""
import threading
import time

import pytest

from test_ui_workflow import window
from sales_manager.research.service import ResearchService
from sales_manager.storage import now
from sales_manager.ui import app
from sales_manager.ui.workers import Probe


@pytest.mark.parametrize('expires', [False, True])
def test_probe_removed_before_dispatch_does_not_consume_a_request(window, qtbot, monkeypatch, expires):
    window.probe_pool.setMaxThreadCount(1)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def probe(self, name, **kwargs):
        calls.append(name)
        entered.set()
        assert release.wait(5)
        return {'settings': {}}

    monkeypatch.setattr(app.ResearchService, 'test_provider', probe, raising=False)
    window.source_checks['gdelt'].click()
    try:
        qtbot.waitUntil(entered.is_set)
        if expires:
            monkeypatch.setattr(app, 'SOURCE_PROBE_SECONDS', .15)
        window.source_checks['rss'].click()
        token = window._source_probes['rss']
        assert window.source_status['rss'].text() == 'В очереди' and token.started_at is None
        if not expires:
            window.source_checks['rss'].click()
        qtbot.waitUntil(lambda: token not in window._probe_workers)
        assert window.source_checks['rss'].isEnabled() and window.source_checks['rss'].text() == 'Проверить'
        assert token.is_set() and token.timed_out is expires
        assert window.source_status['rss'].text() == ('Время проверки истекло' if expires else 'Не проверен')
        assert calls == ['gdelt'] and not window.store.get_setting('search.rss_status')
        # A saturated diagnostic pool cannot starve the primary worker pool.
        done = []
        window.submit(lambda emit: 42, done.append)
        qtbot.waitUntil(lambda: done == [42])
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.workers)
    assert calls == ['gdelt'] and not window._probe_workers and not window._source_probes


@pytest.mark.parametrize('expires', [False, True])
def test_late_completed_probe_cannot_commit_status_after_cancel_or_timeout(window, qtbot, monkeypatch, expires):
    started = threading.Event()
    release = threading.Event()

    def probe(self, name, *, cancel):
        started.set()
        assert release.wait(5)
        return {'settings': {f'search.{name}_status': {'status': 'Работает', 'checked_at': now()}}}

    monkeypatch.setattr(app.ResearchService, 'test_provider', probe, raising=False)
    if expires:
        monkeypatch.setattr(app, 'SOURCE_PROBE_SECONDS', .15)
    window.test_search('wikidata')
    token = window._source_probes['wikidata']
    try:
        qtbot.waitUntil(started.is_set)
        if not expires:
            window.source_checks['wikidata'].click()
        qtbot.waitUntil(token.is_set)
        assert token.timed_out is expires
        assert not window.source_checks['wikidata'].isEnabled()
        assert window.tabs.isEnabled() and not window.busy_overlay.isVisible()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.workers)
    assert not window.store.get_setting('search.wikidata_status')
    assert window.source_status['wikidata'].text() == ('Время проверки истекло' if expires else 'Не проверен')
    assert not window._probe_workers and window.source_checks['wikidata'].isEnabled()
    window.research = ResearchService(window.store, window.secrets)
    window.store.set_setting('search.wikidata_status', {'status': 'Нет результатов', 'checked_at': now()})
    window.update_search_usage()
    assert window.source_status['wikidata'].text() == 'Нет результатов'


def test_probe_deadline_is_decided_by_worker_finish_even_if_ui_is_delayed(window, qtbot):
    results = []
    token = Probe(.1)
    worker_finished = threading.Event()

    def late():
        time.sleep(.15)
        worker_finished.set()
        return 'stale'

    window._submit_probe('test', token, late, results.append, results.append, lambda: None, lambda: None,
                         context='Проверка срока')
    assert worker_finished.wait(3)  # Deliberately hold the UI thread past the timeout.
    qtbot.waitUntil(lambda: not window.workers)
    assert token.timed_out and token.is_set() and not results


def test_status_refreshes_at_deadline_without_issuing_another_request(window, qtbot):
    window.research = ResearchService(window.store, window.secrets)
    window.store.set_setting('search.gdelt_status', {
        'status': 'Временное ограничение', 'retry_until': time.time() + .2})
    window.update_search_usage()
    assert 'повтор после' in window.source_status['gdelt'].text()
    qtbot.waitUntil(lambda: window.source_status['gdelt'].text() == 'Доступна повторная проверка', timeout=2000)
    assert not window.workers and not window.source_status_timer.isActive()


@pytest.mark.parametrize('closing', [False, True])
def test_gmail_cancel_interrupts_transport_and_does_not_save_valid_late_result(window, qtbot, monkeypatch, closing):
    started = threading.Event()
    interrupted = threading.Event()
    saved = []

    def verify(values, password, cancel):
        started.set()
        assert interrupted.wait(4)
        assert cancel.is_set()
        return 'Sent'

    monkeypatch.setattr(window.mail, 'verify_connection', verify, raising=False)
    monkeypatch.setattr(window.mail, 'cancel_network', interrupted.set, raising=False)
    monkeypatch.setattr(app, 'apply_settings', lambda *_args, **_kw: saved.append('connected'))
    window.mail_email.setText('owner@gmail.com')
    window.mail_password.setText('abcdefghijklmnop')
    window.mail_test.click()
    qtbot.waitUntil(started.is_set)
    assert window.mail_test.isEnabled() and window.mail_test.text() == 'Отменить'
    if closing:
        window.close()
    else:
        window.mail_test.click()
    qtbot.waitUntil(lambda: interrupted.is_set() and not window.workers)
    assert not saved and not window.secrets.get('mail_password') and not window._probe_workers
    if closing:
        qtbot.waitUntil(lambda: not window.isVisible())
    else:
        assert window.mail_test.isEnabled() and not window.mail_busy and not window.mail_password.isReadOnly()
        assert window.store.one('SELECT * FROM mail_accounts') is None
