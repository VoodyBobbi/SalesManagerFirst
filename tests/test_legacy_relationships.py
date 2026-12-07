"""Release upgrade rechecks only recognisable automatic false buyer matches."""
import json

import pytest

from sales_manager.storage import Store, now
from sales_manager.storage.store import _RELATIONSHIP_REVIEW


@pytest.mark.parametrize('text,rule,manual,ai,expected', [
    ('Мы сервисный центр по ремонту обуви.', 'activity:electronics', 0, False, 'INSUFFICIENT_EVIDENCE'),
    ('Мы не занимаемся продажей смартфонов.', 'documented_assortment', 0, False, 'INSUFFICIENT_EVIDENCE'),
    ('Мы сервисный центр по ремонту обуви.', 'activity:electronics', 0, True, 'INSUFFICIENT_EVIDENCE'),
    ('Мы сервисный центр по ремонту обуви.', 'activity:electronics', 1, False, 'FIT'),
    ('Мы продаём смартфоны в нашем магазине.', 'documented_assortment', 0, False, 'FIT'),
    ('Наш сервисный центр ремонтирует смартфоны.', 'activity:electronics', 0, False, 'FIT'),
    ('shop: electronics', 'activity:electronics', 0, False, 'FIT'),
])
def test_upgrade_preserves_manual_decisions_and_history(tmp_path, text, rule, manual, ai, expected):
    path = tmp_path / 'legacy.sqlite3'
    store = Store(path)
    pid = store.ensure_product('Смартфон')['id']
    cid = store.execute('INSERT INTO companies(name,created_at) VALUES(?,?)', ('Покупатель', now()))
    sid = store.put_source('https://buyer.example/about', text=text)
    profile = {'rule': rule, 'rule_version': 'activity-fit-v2', 'activities': [
        {'code': 'electronics', 'quote': text, 'source_id': sid}
    ]}
    reason = ('Гипотеза: товар подходит. Основание: «' + text + '»') if ai else ('Факт: «' + text + '». Связь: ассортимент.')
    store.execute('INSERT INTO company_fit(product_id,company_id,status,reason,source_ids,manual,activity_profile,ai_checked_key) VALUES(?,?,?,?,?,?,?,?)',
                  (pid, cid, 'FIT', reason, json.dumps([sid]), manual, json.dumps(profile), 'old-ai' if ai else ''))
    store.execute('INSERT INTO offers(product_id,company_id,subject,body,edited,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                  (pid, cid, 'Тема', 'Правка пользователя', 1, now(), now()))
    store.execute('INSERT INTO mail_messages(product_id,company_id,message_id,direction,body) VALUES(?,?,?,?,?)',
                  (pid, cid, '<legacy@buyer.example>', 'incoming', 'Переписка'))
    store.execute('DELETE FROM settings WHERE key=?', (_RELATIONSHIP_REVIEW,))
    store.close()

    for _ in range(2):
        store = Store(path)
        try:
            assert store.one('SELECT status FROM company_fit')['status'] == expected
            assert store.one('SELECT body,edited FROM offers') == {'body': 'Правка пользователя', 'edited': 1}
            assert store.one('SELECT body FROM mail_messages')['body'] == 'Переписка'
            events = store.query("SELECT details FROM audit_events WHERE event='legacy_relationship_review'")
            assert len(events) == int(expected != 'FIT')
            if events:
                assert json.loads(events[0]['details'])['previous_reason'] == reason
            assert store.one('PRAGMA integrity_check')['integrity_check'] == 'ok'
            assert store.query('PRAGMA foreign_key_check') == []
        finally:
            store.close()


@pytest.mark.parametrize('category,expected', [('mobile_phone', 'FIT'), ('electronics', 'INSUFFICIENT_EVIDENCE')])
def test_upgrade_rechecks_linked_structured_osm_evidence(tmp_path, category, expected):
    path = tmp_path / 'osm.sqlite3'
    store = Store(path)
    pid = store.ensure_product('Смартфон')['id']
    cid = store.execute('INSERT INTO companies(name,created_at) VALUES(?,?)', ('Сервисный центр', now()))
    text = 'Наш сервисный центр работает в Москве.'
    site = store.put_source('https://buyer.example/', text=text)
    osm = store.put_source('https://www.openstreetmap.org/node/123', text='name: Центр; shop: ' + category)
    profile = {'rule': 'activity:electronics', 'rule_version': 'activity-fit-v2',
               'activities': [{'code': 'electronics', 'quote': text, 'source_id': site}]}
    store.execute('INSERT INTO company_fit(product_id,company_id,status,reason,source_ids,activity_profile) VALUES(?,?,?,?,?,?)',
                  (pid, cid, 'FIT', 'Факт: электроника', json.dumps([site, osm]), json.dumps(profile)))
    store.execute('DELETE FROM settings WHERE key=?', (_RELATIONSHIP_REVIEW,))
    store.close()
    store = Store(path)
    try:
        assert store.one('SELECT status FROM company_fit')['status'] == expected
        assert len(store.query("SELECT * FROM audit_events WHERE event='legacy_relationship_review'")) == int(expected != 'FIT')
    finally:
        store.close()


def test_upgrade_rechecks_old_buyer_relationship_against_the_owners_activity(tmp_path):
    path = tmp_path / 'food-buyers.sqlite3'
    store = Store(path)
    product = store.ensure_product('мука')
    for domain, company, text in [
        ('machinery.test', 'Поставщик оборудования',
         'Разрабатываем системы взвешивания муки для кондитерского производства.'),
        ('factory.test', 'Кондитерская фабрика', 'Кондитерская фабрика выпускает печенье и торты.'),
    ]:
        company_id = store.execute('INSERT INTO companies(name,created_at) VALUES(?,?)', (company, now()))
        directory = store.put_source('https://directory.test/' + domain, text='Список пекарен и фабрик.')
        website = store.put_source('https://' + domain, title=company, text=text)
        profile = {'rule': 'activity:confectionery', 'rule_version': 'activity-fit-v16',
                   'activities': [{'code': 'confectionery', 'quote': text, 'source_id': website}]}
        store.execute("""INSERT INTO company_fit(product_id,company_id,status,reason,source_ids,activity_profile)
                         VALUES(?,?,'FIT',?,?,?)""",
                      (product['id'], company_id, text, json.dumps([directory, website]), json.dumps(profile)))
    store.execute('DELETE FROM settings WHERE key=?', (_RELATIONSHIP_REVIEW,))
    store.close()
    store = Store(path)
    try:
        assert store.query('SELECT status FROM company_fit ORDER BY company_id') == [
            {'status': 'INSUFFICIENT_EVIDENCE'}, {'status': 'FIT'}]
    finally:
        store.close()


@pytest.mark.parametrize('has_sale', [False, True])
def test_upgrade_replaces_technical_assortment_evidence_only_with_confirmed_trade(tmp_path, has_sale):
    store = Store(tmp_path / 'technical-sale.sqlite3')
    try:
        product = store.ensure_product('дизельное топливо')['id']
        company = store.execute('INSERT INTO companies(name,created_at) VALUES(?,?)', ('Терминал', now()))
        technical = 'Маркировка дизельного топлива для продажи соответствует установленным правилам.'
        sale = 'Sales of EURO-5 diesel and EURO-5 gasoline'
        technical_id = store.put_source('https://terminal.example/catalog/fuel', text=technical)
        sources = [technical_id]
        if has_sale:
            sources.append(store.put_source('https://terminal.example/', text=sale))
        profile = {'rule': 'documented_assortment', 'rule_version': 'activity-fit-v21', 'activities': [
            {'code': 'documented_assortment', 'quote': technical, 'source_id': technical_id}
        ]}
        store.execute("""INSERT INTO company_fit(product_id,company_id,status,reason,source_ids,activity_profile)
                         VALUES(?,?,'FIT',?,?,?)""",
                      (product, company, technical, json.dumps(sources), json.dumps(profile)))
        store.set_setting('fit.relationship_reviewed_v7', True)
        store.execute('DELETE FROM settings WHERE key=?', (_RELATIONSHIP_REVIEW,))

        store.review_legacy_fit()

        row = store.one('SELECT status,reason,activity_profile FROM company_fit WHERE company_id=?', (company,))
        assert row['status'] == ('FIT' if has_sale else 'INSUFFICIENT_EVIDENCE')
        if has_sale:
            assert sale in row['reason']
            assert json.loads(row['activity_profile'])['activities'][-1]['source_id'] == sources[-1]
    finally:
        store.close()
