import json
from types import SimpleNamespace

from PySide6.QtWidgets import QWidget

from sales_manager.ai import AIService
from sales_manager.research.extraction import parse_page
from sales_manager.storage import Store, now
from sales_manager.ui import dialogs
from sales_manager.ui.dialogs import OfferDialog


def test_structured_contact_arrays_stay_with_owner_and_branches():
    data = {'@graph': [
        {'@id': '#vendor', '@type': 'Organization', 'name': 'Платёжный оператор',
         'url': 'https://payment-office.ru/', 'email': ['billing@payment-office.ru'],
         'telephone': ['+74950001122']},
        {'@id': '#company', '@type': 'https://schema.org/Organization', 'name': 'Покупатель',
         'url': 'https://buyer-shop.ru/', 'email': ['info@buyer-shop.ru', 'Общее <hello@buyer-shop.ru>', {}],
         'telephone': ['+7 (495) 111-22-33', 12345, '8 (495) 111-22-34'],
         'contactPoint': [{'@id': '#purchasing'}, {'contactType': 'website developer', 'email': 'dev@studio.ru'}],
         'department': [{'@id': '#branch'}]},
        {'@id': '#purchasing', '@type': 'ContactPoint', 'email': ['orders@buyer-shop.ru', 'info@buyer-shop.ru'],
         'telephone': ['+74951112233', '84122222222']},
        {'@id': '#branch', '@type': 'LocalBusiness', 'name': 'Филиал Дальний',
         'address': {'addressLocality': 'Владивосток'}, 'email': ['branch@buyer-shop.ru', 'sales@buyer-shop.ru'],
         'telephone': ['8 423 111-22-33', '+74231112234']},
    ]}
    html = ('<p>billing@payment-office.ru +74950001122</p>'
            '<p>branch@buyer-shop.ru +74231112233</p>'
            f'<script type="application/ld+json">{json.dumps(data)}</script>')
    result = parse_page(html, 'https://buyer-shop.ru/contacts', 'Россия')
    assert result['name'] == 'Покупатель'
    assert result['emails'] == ['hello@buyer-shop.ru', 'info@buyer-shop.ru', 'orders@buyer-shop.ru']
    assert result['phones'] == ['+74122222222', '+74951112233', '+74951112234']
    assert '8 (495) 111-22-34' in result['phone_values']
    assert len(result['branches']) == 1
    assert result['branches'][0]['emails'] == ['branch@buyer-shop.ru', 'sales@buyer-shop.ru']
    assert result['branches'][0]['phones'] == ['+74231112233', '+74231112234']


def test_product_metadata_comes_from_declared_product_entities():
    data = {'@graph': [
        {'@type': 'ItemList', 'itemListElement': [{'@type': 'ListItem', 'item': {
            '@type': ['https://schema.org/Product', 'Thing'], 'name': 'Робот для очистки солнечных панелей',
            'description': '<p>Сухая очистка панелей на солнечных электростанциях.</p>',
        }}]},
        {'@type': 'Organization', 'name': 'Покупатель'},
    ]}
    html = (f'<script type="application/ld+json">{json.dumps(data)}</script>'
            '<section itemscope itemtype="https://schema.org/Product">'
            '<meta itemprop="name" content="Промышленный осушитель воздуха">'
            '<p itemprop="description">Для сушки архивов и складов.</p></section>')
    assert parse_page(html, 'https://buyer-shop.ru/catalog')['products'] == [
        {'name': 'Робот для очистки солнечных панелей', 'description': 'Сухая очистка панелей на солнечных электростанциях.'},
        {'name': 'Промышленный осушитель воздуха', 'description': 'Для сушки архивов и складов.'},
    ]


def test_offer_records_inline_permission_for_selected_recipient_only(qtbot, tmp_path, monkeypatch):
    store = Store(tmp_path / 'offer.sqlite3')
    window = QWidget()
    qtbot.addWidget(window)
    window.store = store
    window.product_id = store.ensure_product('кофе')['id']
    window.mail_busy = False
    window.ai = SimpleNamespace()
    company_id = store.execute("INSERT INTO companies(name,created_at) VALUES('Покупатель',?)", (now(),))
    for email in ('orders@buyer-shop.ru', 'office@buyer-shop.ru'):
        store.execute("INSERT INTO company_contacts(company_id,kind,value) VALUES(?,'email',?)", (company_id, email))
    store.execute("INSERT INTO company_fit(product_id,company_id,status) VALUES(?,?,'FIT')",
                  (window.product_id, company_id))
    store.execute("INSERT INTO offers(product_id,company_id,subject,body,created_at,updated_at) "
                  "VALUES(?,?,'Предложение','Текст',?,?)", (window.product_id, company_id, now(), now()))
    store.execute("INSERT INTO mail_accounts(id,email,connected) VALUES(1,'owner@gmail.com',1)")
    preview = OfferDialog(window, company_id)
    qtbot.addWidget(preview)
    assert not preview.permission_button.isHidden()
    preview.permission_basis.setText('Договор')
    preview.permission_evidence.setText('Письменное подтверждение')
    preview.recipient_choice.setCurrentIndex(preview.recipient_choice.findData('office@buyer-shop.ru'))
    assert preview.permission_basis.text() == preview.permission_evidence.text() == ''

    preview.recipient_choice.setCurrentIndex(preview.recipient_choice.findData('orders@buyer-shop.ru'))
    assert preview.permission_basis.text() == 'Договор'
    monkeypatch.setattr(dialogs, 'confirm', lambda *_: False)
    preview.send()
    assert store.query('SELECT email FROM permissions') == []
    assert store.one('SELECT approved FROM offers')['approved'] == 0
    assert preview.save_permission()
    assert preview.permission_button.isHidden()
    assert store.query('SELECT email,basis,evidence FROM permissions') == [
        {'email': 'orders@buyer-shop.ru', 'basis': 'Договор', 'evidence': 'Письменное подтверждение'},
    ]
    assert store.query('SELECT * FROM outbound_attempts') == []
    preview.close()
    store.close()


def test_local_draft_preserves_citations_and_requires_manual_send(qtbot, tmp_path, monkeypatch):
    store = Store(tmp_path / 'local-draft.sqlite3')
    window = QWidget()
    qtbot.addWidget(window)
    window.store = store
    window.secrets = SimpleNamespace(get=lambda *_: '')
    window.ai = AIService(store, window.secrets)
    monkeypatch.setattr(window.ai, '_completion', lambda *_: (_ for _ in ()).throw(AssertionError()))
    window.product_id = store.ensure_product('кофе')['id']
    company_id = store.execute("INSERT INTO companies(name,created_at) VALUES('Кофейня',?)", (now(),))
    quote = 'Мы готовим эспрессо из зернового кофе.'
    url = 'https://coffee-shop.ru/about'
    source_id = store.put_source(url, text=quote)
    store.execute("INSERT INTO company_fit(product_id,company_id,status,reason,source_ids) VALUES(?,?,'FIT',?,?)",
                  (window.product_id, company_id, f'Факт: «{quote}»', json.dumps([source_id])))
    preview = OfferDialog(window, company_id)
    qtbot.addWidget(preview)
    assert preview.body.toPlainText() == ''
    preview.local_draft_button.click()
    assert quote in preview.body.toPlainText() and url in preview.body.toPlainText()
    assert 'без ИИ' in preview.notice.text()
    saved = store.one('SELECT source_ids,approved FROM offers')
    assert json.loads(saved['source_ids']) == [source_id] and not saved['approved']
    assert store.query('SELECT * FROM outbound_attempts') == []
    preview.close()
    store.close()
