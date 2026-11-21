import json

import pytest

from sales_manager.ai.service import AIService, GigaChatBudgetLimit, GigaChatRateLimit
from sales_manager.storage import Store, now


class Keys:
    def get(self, name, default=''):
        return 'test-key' if name == 'gigachat_key' else default


@pytest.fixture
def ai(tmp_path):
    store = Store(tmp_path / 'semantic.sqlite3')
    try:
        yield AIService(store, Keys())
    finally:
        store.close()


def answer(results):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({'results': results})}}]}


def test_market_review_only_accepts_product_evidence_and_caches(ai, monkeypatch):
    evidence = 'Продажи осушителей воздуха выросли на 20% в октябре.'
    other = 'В ноябре число заказов датчиков протечки снизилось.'
    facts = [
        {'product_id': 1, 'product': 'осушители воздуха', 'source_id': 10, 'excerpt': evidence, 'metric': 'sales_growth'},
        {'product_id': 2, 'product': 'датчики протечки', 'source_id': 11, 'excerpt': other, 'metric': 'demand_decline'},
    ]
    valid = {'product_id': 1, 'direction': 'rising', 'reason': 'Продажи выросли на 20%.',
             'source_ids': [10], 'evidence_quote': evidence}
    wrong_source = {**valid, 'source_ids': [11], 'evidence_quote': other}
    wrong_number = {**valid, 'reason': 'Продажи выросли на 80%.'}
    wrong_direction = {**valid, 'direction': 'falling'}
    decline = {'product_id': 2, 'direction': 'falling', 'reason': 'Снижается число заказов.',
               'source_ids': [11], 'evidence_quote': other}
    calls = []

    def complete(model, system, prompt, schema, operation):
        calls.append(operation)
        assert set(json.loads(prompt)) == {'1', '2'}
        return answer([wrong_source, wrong_number, wrong_direction, valid, decline])

    monkeypatch.setattr(ai, '_completion', complete)
    assert ai.review_market(facts) == [valid, decline]
    assert ai.review_market(facts) == [valid, decline]
    assert calls == ['market_review']


def test_buyer_plan_receives_only_supported_search_descriptors(ai, monkeypatch):
    quote = 'Оборудование используется для сушки помещений после ремонта.'
    valid = {'segment': 'подрядчики по ремонту помещений', 'source_id': 9, 'evidence_quote': quote}
    calls = []

    def complete(*args):
        calls.append(args[-1])
        return answer([{**valid, 'source_id': 87}, {**valid, 'segment': 'https://example.test/path'}, valid])

    monkeypatch.setattr(ai, '_completion', complete)
    facts = [{'source_id': 9, 'excerpt': quote}]
    assert ai.review_buyer_segments('Промышленный осушитель', facts) == [valid['segment']]
    assert ai.review_buyer_segments('Промышленный осушитель', facts) == [valid['segment']]
    assert calls == ['buyer_plan']


def company_fixture(store, pid, name, text, index):
    cid = store.execute('INSERT INTO companies(name,url,created_at) VALUES(?,?,?)', (name, 'https://buyer.test/', now()))
    sid = store.put_source(f'https://buyer.test/{index}', text=text)
    store.execute('INSERT INTO company_fit(product_id,company_id,status,reason,source_ids) VALUES(?,?,?,?,?)',
                  (pid, cid, 'INSUFFICIENT_EVIDENCE', 'Нужна проверка.', json.dumps([sid])))
    return cid, sid


def test_company_batch_saves_individually_and_reuses_explicit_review_cache(ai, monkeypatch):
    store = ai.store
    pid = store.ensure_product('Принтер')['id']
    quotes = ['Мы печатаем книги и учебники для школ.', 'Мы печатаем инструкцию для каждой партии продукции.']
    cards = [company_fixture(store, pid, f'Типография {index}', quote, index)
             for index, quote in enumerate(quotes)]
    pairs = [(pid, cid) for cid, _ in cards]
    calls = []

    def complete(model, system, prompt, schema, operation):
        calls.append(operation)
        entries = json.loads(prompt)
        assert [item['slot'] for item in entries] == [1, 2]
        common = {'status': 'FIT', 'reason': 'Гипотеза: принтер подходит для печати документов.'}
        first = {**common, 'slot': 1, 'source_ids': [cards[0][1]], 'evidence_quote': quotes[0]}
        mixed = {**common, 'slot': 2, 'source_ids': [cards[0][1]], 'evidence_quote': quotes[0]}
        return answer([mixed, first])

    monkeypatch.setattr(ai, '_completion', complete)
    result = ai.assess_fit_batch(pairs)
    assert list(result) == [pairs[0]]
    assert ai.assess_fit_batch(pairs) == {}
    assert ai.assess_fit(*pairs[0])['status'] == 'FIT'
    assert store.one('SELECT status FROM company_fit WHERE company_id=?', (pairs[1][1],))['status'] == 'INSUFFICIENT_EVIDENCE'
    assert calls == ['fit_batch']


@pytest.mark.parametrize('error', [GigaChatRateLimit, GigaChatBudgetLimit])
def test_batch_rejection_before_transmission_preserves_pending_local_decisions(ai, monkeypatch, error):
    store = ai.store
    pid = store.ensure_product('Принтер')['id']
    pairs = [(pid, company_fixture(store, pid, f'Типография {i}', 'Мы печатаем школьные учебники.', i)[0])
             for i in range(2)]

    def rate_limit(*args):
        raise error('Попробуйте позже.')

    monkeypatch.setattr(ai, '_completion', rate_limit)
    assert ai.assess_fit_batch(pairs) == {}
    assert store.query('SELECT status,ai_checked_key FROM company_fit') == [
        {'status': 'INSUFFICIENT_EVIDENCE', 'ai_checked_key': ''}] * 2


def test_offer_context_keeps_late_quote_and_more_than_four_brief_sources(ai):
    store = ai.store
    pid = store.ensure_product('Принтер')['id']
    cid, _ = company_fixture(store, pid, 'Типография', 'Сведения о компании.', 0)
    store.execute("UPDATE companies SET region='Урал',branch_name='Филиал' WHERE id=?", (cid,))
    quotes = [f'Мы печатаем продукцию серии {i} на своей площадке.' for i in range(6)]
    source_ids = []
    activities = []
    for i, quote in enumerate(quotes, start=1):
        text = ('Длинная навигация по сайту. ' * 60 if i == 1 else '') + quote
        sid = store.put_source(f'https://buyer.test/facts/{i}', text=text, published_at='2026-10-01')
        source_ids.append(sid)
        activities.append({'source_id': sid, 'quote': quote, 'label': f'Серия {i}'})
    store.execute("UPDATE company_fit SET status='FIT',reason=?,source_ids=?,activity_profile=? WHERE company_id=?",
                  ('Основание: «' + quotes[0] + '»', json.dumps(source_ids), json.dumps({'activities': activities}), cid))
    card = ai._card(pid, cid)
    assert [source['id'] for source in card['sources']] == source_ids
    assert all(quote in source['text'] for quote, source in zip(quotes, card['sources']))
    assert card['sources'][0]['published_at'] == '2026-10-01'
    assert len(card['activities']) == 6
    assert card['location'] == {'region': 'Урал', 'branch_name': 'Филиал'}


def test_usage_breakdown_retains_archived_counts(ai):
    store = ai.store
    store.execute("INSERT INTO usage_totals VALUES('2025-01','gigachat','fit',60,0,2)")
    store.execute("INSERT INTO usage_log(provider,operation,input_tokens,output_tokens,created_at) VALUES('gigachat','fit',20,5,?)", (now(),))
    store.execute("INSERT INTO usage_log(provider,operation,input_tokens,output_tokens,created_at) VALUES('gigachat','offer',NULL,NULL,?)", (now(),))
    assert ai.usage_by_operation() == {'fit': {'tokens': 85, 'requests': 3, 'unknown_requests': 0},
                                       'offer': {'tokens': 0, 'requests': 1, 'unknown_requests': 1}}
