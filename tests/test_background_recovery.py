"""A user can keep working on either tab while a session continues."""
import json
import threading
import time

import pytest

from test_market_ui_next import saved_market
from test_ui_workflow import window
from sales_manager.research.service import ResearchService
from sales_manager.storage import now
from sales_manager.ui import app


def schedule_market(window, monkeypatch, qtbot, resume, *, seconds=3600):
    run = saved_market(window, monkeypatch, 'complete', 4)
    window.store.execute("UPDATE job_runs SET reason='source_cooldown_exhausted' WHERE id=?", (run,))
    due = time.time() + seconds
    window.store.execute("INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,'later',?,'deferred')",
                         (run, json.dumps(dict(phase='search', provider='gdelt', ready_at=due))))
    monkeypatch.setattr(window.research, 'research_market', lambda countries, *_: {
        'run_id': run, 'status': 'complete', 'ranking': app.market_ranking(window.store, countries)}, raising=False)
    monkeypatch.setattr(window.research, 'resume_market', resume, raising=False)
    window.start_market()
    qtbot.waitUntil(lambda: not window.workers)
    assert window._recovery_run()[0]['ready_at'] == due and window.recovery_timer.isActive()
    assert window.market_table.rowCount() == 4 and window.market_table.isEnabled()
    assert window.market_cancel_followup.isVisible() and not window.busy_overlay.spinner.timer.isActive()
    window.store.execute("UPDATE job_queue SET payload=json_set(payload,'$.ready_at',0) WHERE run_id=?", (run,))
    return run


@pytest.mark.parametrize('action', ['cancel', 'regions', 'buyers'])
def test_background_run_never_claims_foreground_or_overwrites_cancellation(window, qtbot, monkeypatch, action):
    started, release = threading.Event(), threading.Event()
    calls = []

    def resume(run, countries, emit, token):
        calls.append((run, countries, token.source_recovery))
        started.set()
        try:
            assert release.wait(5)
            assert token.is_set()
            # Simulate the worker committing just after a click or a country change.
            window.store.execute("""UPDATE job_runs SET status='interrupted',reason='shutdown' WHERE id=?""", (run,))
            window.store.execute("UPDATE job_queue SET payload=json_set(payload,'$.ready_at',?) WHERE run_id=?",
                                 (time.time() + 600, run))
            return {'run_id': run, 'status': 'interrupted', 'ranking': {'rows': []}}
        finally:
            calls.append(('cancelled', token.is_set()))

    run = schedule_market(window, monkeypatch, qtbot, resume)
    window.recover_research()
    try:
        qtbot.waitUntil(started.is_set)
        assert window.research_cancel and window._background_research
        assert window._foreground_worker is None and window.country_button.isEnabled()
        for tab in (2, 1, 0):
            window.tabs.setCurrentIndex(tab)
            assert window.busy_overlay.isHidden() and not window.busy_overlay.spinner.timer.isActive()
        assert 'в фоне' in window.market_research_notice.text()
        assert window.market_table.rowCount() == 4 and window.market_cancel_followup.isEnabled()
        if action == 'cancel':
            window.market_cancel_followup.click()
        elif action == 'regions':
            class Choose:
                def __init__(self, *_):
                    pass

                def exec(self):
                    return True

                def selected(self):
                    return ['Казахстан']
            monkeypatch.setattr(app, 'CountriesDialog', Choose)
            window.choose_countries()
        else:
            product = window.store.ensure_product('Картон')['id']
            window.open_product(product)

            def buyers(pid, countries, emit, token, **kw):
                calls.append(('buyers', pid, countries, token.source_recovery))
                return {'status': 'complete', 'count': 0}

            monkeypatch.setattr(window.research, 'find_companies', buyers, raising=False)
            window.company_start.click()
            assert window._queued_research and window._queued_research[0] == 'companies'
        assert window.research_cancel.is_set()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.workers)
    assert calls[:2] == [(run, ['Россия'], True), ('cancelled', True)]
    if action == 'buyers':
        assert calls[2:] == [('buyers', product, ['Россия'], False)]
        assert window.market_table.rowCount() == 4
        assert window._recovery_run()[0]['id'] == run
    else:
        window.recover_research()
        assert not window.recovery_timer.isActive() and not window.workers and window._recovery_run() is None
        if action == 'cancel':
            assert window.store.one("SELECT reason FROM job_runs WHERE id=?", (run,))['reason'] == 'user'
            assert window.market_table.rowCount() == 4 and 'отменён' in window.market_research_notice.text()
        else:
            assert window.countries == ['Казахстан'] and not window._session_research_runs
            assert window.market_table.rowCount() == 0 and not window._market_run_id
    assert window.busy_overlay.isHidden()


@pytest.mark.parametrize('seconds', [60, 3600, 86399])
def test_changed_region_drops_scheduled_work_even_after_switching_back(window, qtbot, monkeypatch, seconds):
    calls = []
    schedule_market(window, monkeypatch, qtbot, lambda *_: calls.append(1), seconds=seconds)
    for selected in (['Узбекистан'], ['Россия']):
        class Choose:
            def __init__(self, *_):
                pass

            def exec(self):
                return True

            def selected(self):
                return selected

        monkeypatch.setattr(app, 'CountriesDialog', Choose)
        window.choose_countries()
        window.recover_research()
        qtbot.waitUntil(lambda: not window.workers)
        assert not calls and not window.recovery_timer.isActive() and not window._session_research_runs


@pytest.mark.parametrize('status,reason', [('complete', 'company_sources_limited'),
                                          ('complete_partial', 'source_cooldown')])
def test_company_recovery_obeys_real_deadline_and_stops_without_progress(window, qtbot, monkeypatch, status, reason):
    pid = window.store.ensure_product('Бумага')['id']
    window.open_product(pid)
    run = window.store.execute("""INSERT INTO job_runs(kind,product_id,status,reason,countries,created_at,updated_at)
        VALUES('companies',?,?,?,?,?,?)""",
        (pid, status, reason, json.dumps(window.countries, ensure_ascii=False), now(), now()))
    window.store.execute("INSERT INTO job_queue(run_id,task_key,payload,status) VALUES(?,'task',?,'deferred')",
                         (run, json.dumps(dict(phase='search', provider='wikidata', query='бумага'))))
    when = time.time() + 3600
    window.store.set_setting('search.wikidata_status', {'status': 'Временное ограничение', 'retry_until': when})
    service = ResearchService(window.store, window.secrets)
    window.research = service
    calls = []

    def resumed(saved, product, countries, emit, token):
        calls.append((saved, product, token.source_recovery))
        return {'status': status, 'run_id': saved}

    monkeypatch.setattr(service, 'resume_companies', resumed)
    window.start_research('companies', run_id=run)
    qtbot.waitUntil(lambda: not window.workers)
    assert window.company_cancel_followup.isVisible() and window.busy_overlay.isHidden()
    assert window._recovery_run()[0]['ready_at'] == when
    window.recover_research()
    assert calls == [(run, pid, False)]
    window.store.set_setting('search.wikidata_status', {})
    window.recover_research()
    qtbot.waitUntil(lambda: not window.workers)
    window.recover_research()
    assert calls == [(run, pid, False), (run, pid, True)]
    assert not window.workers and window._recovery_run() is None and not window.recovery_timer.isActive()
    assert not window.company_cancel_followup.isVisible()
