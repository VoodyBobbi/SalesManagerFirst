import hashlib
import json
import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from sales_manager.ai.service import (AIService, GigaChatBudgetLimit, GigaChatRateLimit,
                                      PossiblyChargedError, ReviewAwaitingReconciliation)
from sales_manager.storage import Store, now
from sales_manager.storage.migrations import MIGRATIONS, migrate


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


def test_automatic_research_cannot_consume_tokens_without_credential_bound_consent(ai, monkeypatch):
    from sales_manager.research.service import ResearchService
    requests = []
    monkeypatch.setattr(ai, '_request', lambda *args, **kwargs: requests.append(args))
    researcher = ResearchService(ai.store, ai.secrets)
    with researcher._research_ai_transport(ai):
        with pytest.raises(GigaChatBudgetLimit):
            ai._complete_locked('GigaChat-2', '', '', {}, 'market_review')
    assert not requests
    assert ai.store.token_usage() == 0
    ai.store.set_setting('ai.scope', 'GIGACHAT_API_B2B')
    ai.store.set_setting('ai.token_limit', 1000)
    ai.store.set_setting('ai.research_authorization', {
        'key_hash': hashlib.sha256(b'other-key').hexdigest(), 'scope': 'GIGACHAT_API_B2B'})
    assert not ai.research_completions_allowed()


@pytest.mark.parametrize('legacy', [False, True])
def test_product_name_cache_preserves_literal_quote_after_canonicalization(ai, monkeypatch, legacy):
    name = 'офисные кресла для сотрудников'
    quote = f'В России вырос спрос на {name}.'
    candidates = [{'name': name, 'context': quote, 'source_id': 1}]
    calls = []

    def complete(*args):
        calls.append(args[-1])
        return answer([{'slot': 0, 'kind': name, 'is_product': True,
                        'needs_research': False, 'evidence_quote': quote}])

    monkeypatch.setattr(ai, '_completion', complete)
    result = ai.review_product_names(candidates)
    assert result[0]['kind'] != name
    assert result[0]['source_kind'] == name
    if legacy:
        old = [{key: value for key, value in result[0].items() if key != 'source_kind'}]
        ai.store.execute('UPDATE cache SET value=?', (json.dumps(old, ensure_ascii=False),))
    assert ai.review_product_names(candidates) == result
    assert calls == ['product_names']


@pytest.mark.parametrize('name,kind,context,quote,accepted', [
    ('новые флюксорезонаторы', 'флюксорезонаторы',
     'В России в октябре 2026 года вырос спрос на новые флюксорезонаторы.',
     'В России в октябре 2026 года вырос спрос на новые флюксорезонаторы.', True),
    ('чехлы для смартфонов', 'смартфонов',
     'В России вырос спрос на чехлы для смартфонов.',
     'В России вырос спрос на чехлы для смартфонов.', False),
    ('комплекты фильтров', 'фильтров',
     'В России вырос спрос на комплекты фильтров.',
     'В России вырос спрос на комплекты фильтров.', False),
    ('новые флюксорезонаторы', 'флюксорезонаторы',
     'В России вырос спрос на новые флюксорезонаторы. На выставке показали флюксорезонаторы.',
     'На выставке показали флюксорезонаторы.', False),
    ('новые флюксорезонаторы', 'криостаты',
     'В России вырос спрос на новые флюксорезонаторы. На выставке показали криостаты.',
     'В России вырос спрос на новые флюксорезонаторы. На выставке показали криостаты.', False),
])
def test_product_name_refinement_stays_with_the_same_confirmed_demand(ai, monkeypatch, name, kind, context, quote, accepted):
    monkeypatch.setattr(ai, '_completion', lambda *_: answer([
        {'slot': 0, 'kind': kind, 'is_product': True, 'evidence_quote': quote}]))
    candidates = [{'name': name, 'context': context, 'source_id': 1}]
    result = ai.review_product_names(candidates)
    assert bool(result) == accepted
    if accepted:
        assert result[0]['kind'] == kind
        assert ai.review_product_names(candidates) == result


@pytest.mark.parametrize('operation', ['product_names', 'buyer_plan', 'market_review'])
def test_empty_evidence_cache_ttl(ai, monkeypatch, operation):
    calls = []

    def complete(*args):
        calls.append(args[-1])
        return answer([])

    clock = time.time()
    monkeypatch.setattr('sales_manager.ai.service.time.time', lambda: clock)
    monkeypatch.setattr(ai, '_completion', complete)

    def review():
        return ai._review_evidence(operation, {'fact': 'Evidence'}, 'Instructions', {}, list)

    assert review() == review() == []
    if operation == 'market_review':
        assert calls == [operation, operation]
        assert not ai.store.query('SELECT key FROM cache')
    else:
        assert calls == [operation]
        assert ai.store.one('SELECT expires_at FROM cache')['expires_at'] == clock + 86400
        clock += 86400
        assert review() == []
        assert calls == [operation, operation]


def test_wrong_evidence_response_shape_is_retryable(ai, monkeypatch):
    monkeypatch.setattr(ai, '_completion', lambda *_: answer({}))
    with pytest.raises(RuntimeError, match='временно недоступна'):
        ai._review_evidence('product_names', {'fact': 'Evidence'}, 'Instructions', {}, list)
    assert not ai.store.query('SELECT key FROM cache')


def test_upgrade_caps_legacy_empty_reviews_and_preserves_usage_reserves(tmp_path):
    with closing(sqlite3.connect(tmp_path / 'old.sqlite3')) as db:
        for version in range(1, 11):
            db.executescript(MIGRATIONS[version])
        db.execute('PRAGMA user_version=10')
        clock = db.execute('SELECT unixepoch()').fetchone()[0]
        expiry = clock + 30 * 86400
        db.executemany('INSERT INTO cache VALUES(?,?,?)', [
            ('product_names:empty', '[]', expiry), ('buyer_plan:empty', '[]', expiry),
            ('product_names:positive', '[1]', expiry), ('market_review:empty', '[]', expiry),
            ('buyer_plan:expires_soon', '[]', clock + 10),
        ])
        db.execute("INSERT INTO ai_review_holds VALUES('product_names:lost')")
        db.execute("UPDATE settings SET value='123' WHERE key='ai.unconfirmed_tokens'")
        db.commit()
        migrate(db)
        current = db.execute('SELECT unixepoch()').fetchone()[0]
        expiries = dict(db.execute('SELECT key,expires_at FROM cache'))
        for key in ('product_names:empty', 'buyer_plan:empty'):
            assert clock + 86400 <= expiries.pop(key) <= current + 86400
        assert expiries == {
            'product_names:positive': expiry, 'market_review:empty': expiry,
            'buyer_plan:expires_soon': clock + 10,
        }
        assert db.execute('SELECT review_key FROM ai_review_holds').fetchall() == [('product_names:lost',)]
        assert db.execute("SELECT value FROM settings WHERE key='ai.unconfirmed_tokens'").fetchone() == ('123',)


def test_market_review_only_accepts_product_evidence_and_caches(ai, monkeypatch):
    evidence = 'Продажи осушителей воздуха выросли на 20% в октябре.'
    other = 'В ноябре число заказов датчиков протечки снизилось.'
    facts = [
        {'product_id': 1, 'product': 'осушители воздуха', 'source_id': 10, 'excerpt': evidence, 'metric': 'sales_growth',
         'url': 'https://market.example/press/archive/2026/10/detailed-sales-release', 'country': 'Россия',
         'period': '2026-10', 'scope': 'розничные магазины издателя'},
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
        payload = json.loads(prompt)
        assert set(payload) == {'1', '2'}
        first, = payload['1']['facts']
        assert first['publisher'] == 'market.example'
        assert 'url' not in first
        assert (first['source_id'], first['excerpt'], first['period'], first['scope']) == (
            10, evidence, '2026-10', 'розничные магазины издателя')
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
    before = time.time()
    assert ai.review_buyer_segments('Промышленный осушитель', facts) == [valid['segment']]
    assert ai.review_buyer_segments('Промышленный осушитель', facts) == [valid['segment']]
    assert calls == ['buyer_plan']
    assert before + 30 * 86400 <= ai.store.one('SELECT expires_at FROM cache')['expires_at'] <= time.time() + 30 * 86400


@pytest.mark.parametrize('operation', ['market_review', 'product_names', 'buyer_plan'])
def test_lost_semantic_response_does_not_become_a_cached_result(ai, monkeypatch, operation):
    calls = []
    def request(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise httpx.ReadTimeout('response lost')
        return {**answer([{'value': 2}]), 'usage': {'prompt_tokens': 5, 'completion_tokens': 3}}
    monkeypatch.setattr(ai, '_request', request)

    def review(service):
        return service._review_evidence(operation, {'fact': 'Evidence'}, 'Instructions',
                                        {'value': {'type': 'integer'}}, list)
    with pytest.raises(PossiblyChargedError):
        review(ai)
    assert not ai.store.query('SELECT key FROM cache')
    assert ai.store.get_setting('ai.unconfirmed_tokens') > 0
    ai.store.close()
    reopened = Store(ai.store.path)
    try:
        restarted = AIService(reopened, Keys())
        monkeypatch.setattr(restarted, '_request', request)
        with pytest.raises(ReviewAwaitingReconciliation):
            review(restarted)
        assert len(calls) == 1
        restarted.reconcile_uncertain_usage(12)
        assert review(restarted) == [{'value': 2}]
        assert review(restarted) == [{'value': 2}]
        assert len(calls) == 2 and reopened.token_usage() == 20
    finally:
        reopened.close()


def company_fixture(store, pid, name, text, index):
    cid = store.execute('INSERT INTO companies(name,url,created_at) VALUES(?,?,?)', (name, 'https://buyer.test/', now()))
    sid = store.put_source(f'https://buyer.test/{index}', text=text)
    store.execute('INSERT INTO company_fit(product_id,company_id,status,reason,source_ids) VALUES(?,?,?,?,?)',
                  (pid, cid, 'INSUFFICIENT_EVIDENCE', 'Нужна проверка.', json.dumps([sid])))
    return cid, sid


def test_offer_card_includes_cached_market_context_as_separate_cited_sources(ai):
    store = ai.store
    pid = store.ensure_product('кофе')['id']
    company_id, company_source_id = company_fixture(
        store, pid, 'Кафе', 'Наше кафе готовит завтраки и обеды для посетителей.', 101)
    store.execute("UPDATE companies SET country='Россия' WHERE id=?", (company_id,))
    store.execute("UPDATE company_fit SET status='FIT',reason=?,activity_profile=? WHERE product_id=? AND company_id=?",
                  ('Гипотеза: товар может использоваться в кафе.',
                   json.dumps({'activities': []}), pid, company_id))
    market_text = 'В России в 2026 году вырос спрос на кофе для офисов.'
    market_source_id = store.put_source('https://market.test/coffee', 'Рынок кофе', market_text,
                                        '2026-10-01')
    payload = json.dumps([pid, 'Россия'], ensure_ascii=False, sort_keys=True, default=str)
    cache_key = 'offer-market-context:v1:' + hashlib.sha256(payload.encode()).hexdigest()
    store.execute('INSERT INTO cache(key,value,expires_at) VALUES(?,?,?)',
                  (cache_key, json.dumps([{'source_id': market_source_id, 'excerpt': market_text,
                                           'published_at': '2026-10-01', 'country': 'Россия',
                                           'url': 'https://market.test/coffee'}], ensure_ascii=False),
                   time.time() + 3600))

    card = ai._card(pid, company_id)
    assert card['market_context'][0]['source_id'] == market_source_id
    assert {source['id'] for source in card['sources']} == {company_source_id, market_source_id}
    market_source = next(source for source in card['sources'] if source['id'] == market_source_id)
    assert market_source['role'] == 'market_context'
    assert market_source['published_at'] == '2026-10-01'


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
        common = {'status': 'FIT', 'reason': 'Гипотеза: принтер подходит для печати документов.'}
        if operation == 'fit':
            assert entries['company'] == 'Типография 1'
            value = {**common, 'source_ids': [cards[1][1]], 'evidence_quote': quotes[1]}
            return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(value)}}]}
        assert [item['slot'] for item in entries] == [1, 2]
        first = {**common, 'slot': 1, 'source_ids': [cards[0][1]], 'evidence_quote': quotes[0]}
        mixed = {**common, 'slot': 2, 'source_ids': [cards[0][1]], 'evidence_quote': quotes[0]}
        return answer([mixed, first])

    monkeypatch.setattr(ai, '_completion', complete)
    result = ai.assess_fit_batch(pairs)
    assert list(result) == [pairs[0]]
    assert store.one('SELECT status FROM company_fit WHERE company_id=?', (pairs[1][1],))['status'] == 'INSUFFICIENT_EVIDENCE'
    assert list(ai.assess_fit_batch(pairs)) == [pairs[1]]
    assert ai.assess_fit(*pairs[0])['status'] == 'FIT'
    assert calls == ['fit_batch', 'fit']


def test_company_batch_finds_late_activity_and_respects_refusals(ai, monkeypatch):
    store = ai.store
    pid = store.ensure_product('Принтер')['id']
    activity = 'Мы используем принтеры для выпуска учебников и методических пособий.'
    refusal = 'Мы не закупаем принтеры.'
    noise = 'Меню сайта. Каталог разделов. ' * 30
    pairs, decisive = [], []
    for index in range(2):
        cid, sid = company_fixture(store, pid, f'Типография {index}', noise, index)
        ids = [sid, store.put_source(f'https://buyer.test/{index}/menu', text=noise)]
        ids.append(store.put_source(f'https://buyer.test/{index}/works', text=noise + activity))
        decisive.append(ids[-1])
        if index:
            ids.append(store.put_source(f'https://buyer.test/{index}/refusal', text=noise + refusal))
        store.execute('UPDATE company_fit SET source_ids=? WHERE company_id=?', (json.dumps(ids), cid))
        pairs.append((pid, cid))
    calls = []

    def complete(model, system, prompt, schema, operation):
        calls.append(operation)
        entries = json.loads(prompt)
        for slot, entry in enumerate(entries):
            sources = entry['sources']
            assert len(json.dumps(sources, ensure_ascii=False, separators=(',', ':'))) <= 1300
            assert sum(activity in source['text'] and source['id'] == decisive[slot] for source in sources) == 1
            assert len({source['text'] for source in sources}) == len(sources)
        assert any(refusal in source['text'] for source in entries[1]['sources'])
        # A conflicting model result cannot override a refusal in the underlying sources.
        return answer([{'slot': entry['slot'], 'status': 'FIT', 'reason': 'Гипотеза: подходит учебной типографии.',
                        'source_ids': [sid], 'evidence_quote': activity} for entry, sid in zip(entries, decisive)])

    monkeypatch.setattr(ai, '_completion', complete)
    result = ai.assess_fit_batch(pairs)
    assert [result[pair]['status'] for pair in pairs] == ['FIT', 'INSUFFICIENT_EVIDENCE']
    assert ai.assess_fit(*pairs[0]) == result[pairs[0]]
    assert calls == ['fit_batch']


def test_batch_evidence_format_keeps_existing_lost_fit_hold(ai, monkeypatch):
    store = ai.store
    pid = store.ensure_product('Принтер')['id']
    cid, _ = company_fixture(store, pid, 'Типография', 'Мы печатаем книги и учебники для школ.', 0)
    pair = (pid, cid)
    old_hold = ai._fit_context(*pair)[-1]
    store.execute('INSERT INTO ai_review_holds VALUES(?)', (old_hold,))
    store.set_setting('ai.unconfirmed_tokens', 123)
    monkeypatch.setattr(ai, '_completion', lambda *_: pytest.fail('Unexpected repeat of an unsettled FIT request'))
    assert ai.assess_fit_batch([pair]) == {}
    assert store.get_setting('ai.unconfirmed_tokens') == 123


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
