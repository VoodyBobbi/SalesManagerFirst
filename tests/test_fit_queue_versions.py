from types import SimpleNamespace

import pytest

from sales_manager.research.service import ResearchService
from sales_manager.storage import Store, now


@pytest.mark.parametrize('stale_accepted', [False, True])
def test_same_pass_retries_only_the_fit_job_with_updated_facts(tmp_path, monkeypatch, stale_accepted):
    store = Store(tmp_path / 'research.sqlite3')
    research = ResearchService(store, {})
    product_id = store.ensure_product('офисное кресло')['id']
    company_ids = [store.execute('INSERT INTO companies(name,created_at) VALUES(?,?)', (name, now()))
                   for name in ('Первая компания', 'Вторая компания')]
    tasks = [{'phase': 'fit_review', 'company_id': company_id} for company_id in company_ids]
    refreshed = (product_id, company_ids[0])
    unchanged = (product_id, company_ids[1])
    for pair in (refreshed, unchanged):
        store.execute("""INSERT INTO company_fit(product_id,company_id,status,reason,fit_key)
            VALUES(?,?,'INSUFFICIENT_EVIDENCE','','original-facts')""", pair)

    attempts = []

    def assess_fit_batch(pairs, *, on_unavailable):
        attempts.append({pair: store.one('SELECT fit_key FROM company_fit WHERE product_id=? AND company_id=?',
                                         pair)['fit_key'] for pair in pairs})
        if len(attempts) == 1:
            with store.db as db:
                db.execute("UPDATE company_fit SET fit_key='new-facts' WHERE product_id=? AND company_id=?", refreshed)
                research._enqueue(research._active_run_id, tasks[0], connection=db)
            return {refreshed: {}} if stale_accepted else {}
        assert len(attempts) == 2
        return {refreshed: {}}

    monkeypatch.setattr(research, '_semantic_service', lambda _: SimpleNamespace(assess_fit_batch=assess_fit_batch))
    try:
        result = research._run('companies', product_id, ['Россия'], tasks, {}, lambda _: None, None)
        assert attempts == [{refreshed: 'original-facts', unchanged: 'original-facts'}, {refreshed: 'new-facts'}]
        assert result['status'] == 'complete_partial' and result['fit_pending'] == 1
        assert [row['status'] for row in store.query('SELECT status FROM job_queue ORDER BY id')] == ['done', 'pending']
    finally:
        store.close()


def test_ambiguous_buyer_is_queued_for_semantic_review_without_contacts(tmp_path):
    store = Store(tmp_path / 'no-contact-fit.sqlite3')
    research = ResearchService(store, {})
    product = store.ensure_product('Упаковочные коробки')
    company_id = store.execute('INSERT INTO companies(name,country,created_at) VALUES(?,?,?)',
                               ('Производственная компания', 'Россия', now()))
    quote = 'Мы производим товары для дома и поставляем продукцию магазинам.'
    source_id = store.put_source('https://manufacturer.example/about', 'О компании', quote)
    run_id = store.execute("INSERT INTO job_runs(kind,product_id,status,countries,created_at,updated_at) "
                            "VALUES('companies',?,'running','[\"Россия\"]',?,?)",
                            (product['id'], now(), now()))
    research._active_run_id = run_id
    research._active_kind = 'companies'
    try:
        research._persist_fit(
            product['id'], company_id, product, [], {}, 'Россия',
            'INSUFFICIENT_EVIDENCE', 'Есть производственная деятельность; нужна смысловая оценка.', 1,
            {'activities': [{'code': 'manufacturer', 'label': 'производство', 'quote': quote,
                             'source_id': source_id}], 'relationship': 'упаковка может использоваться для отгрузки продукции'},
            [source_id], [], False, [], set(), 'Производственная компания', lambda _message: None)
        queued = store.one("SELECT payload,status FROM job_queue WHERE run_id=?", (run_id,))
        assert queued and queued['status'] == 'pending'
        assert 'fit_review' in queued['payload']
        assert store.one('SELECT COUNT(*) AS n FROM company_contacts WHERE company_id=?', (company_id,))['n'] == 0
    finally:
        store.close()


def test_saved_fit_review_queue_does_not_require_email_or_phone(tmp_path):
    store = Store(tmp_path / 'saved-no-contact-fit.sqlite3')
    research = ResearchService(store, {})
    product = store.ensure_product('Упаковочные коробки')
    company_id = store.execute('INSERT INTO companies(name,country,created_at) VALUES(?,?,?)',
                               ('Производственная компания', 'Россия', now()))
    store.execute("""INSERT INTO company_fit(product_id,company_id,status,reason,source_ids,potential,
        activity_profile,fit_key,ai_checked_key,checked_at)
        VALUES(?,?,'INSUFFICIENT_EVIDENCE','Есть основание','[]',1,?,'facts-v1','',?)""",
        (product['id'], company_id, '{"activities":[{"code":"manufacturer","quote":"Производим продукцию"}]}', now()))
    run_id = store.execute("INSERT INTO job_runs(kind,product_id,status,countries,created_at,updated_at) "
                            "VALUES('companies',?,'running','[\"Россия\"]',?,?)",
                            (product['id'], now(), now()))
    try:
        research._queue_saved_fit_reviews(run_id, product['id'], ['Россия'])
        queued = store.one("SELECT payload,status FROM job_queue WHERE run_id=?", (run_id,))
        assert queued and queued['status'] == 'pending' and 'fit_review' in queued['payload']
        assert store.one('SELECT COUNT(*) AS n FROM company_contacts WHERE company_id=?', (company_id,))['n'] == 0
    finally:
        store.close()
