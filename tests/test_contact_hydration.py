import json
from types import SimpleNamespace

import pytest

from sales_manager.research.extraction import parse_page
from sales_manager.research.providers import SearchResult
from sales_manager.research.safe_http import FetchError, FetchResult
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store


def test_noscript_fallback_provides_contacts_without_running_scripts():
    page = parse_page('''<title>Кофейня</title><div id="contacts"></div>
        <script>loadContacts();</script>
        <noscript><section><a href="mailto:hello@coffee-shop.ru">Email</a>
        <a href="tel:+79996001234">Телефон</a></section></noscript>''',
        'https://coffee-shop.ru/contacts', 'Россия')
    assert page['emails'] == ['hello@coffee-shop.ru']
    assert page['phones'] == ['+79996001234']


def hydrated(data, script='next'):
    text = json.dumps(data, ensure_ascii=False)
    if script == 'state':
        return '<script>window.__INITIAL_STATE__ = ' + text + ';</script>'
    return '<script id="__NEXT_DATA__" type="application/json">' + text + '</script>'


@pytest.mark.parametrize('script', ['next', 'state'])
def test_json_state_keeps_company_branch_and_vendor_contacts_separate(script):
    company = {'name': 'Покупатель', 'url': 'https://buyer-shop.ru/',
               'contacts': [{'email': ['sales@buyer-shop.ru', 'info@buyer-shop.ru'],
                             'phone': ['8 (495) 123-45-67', '+7 495 123-45-67']},
                            {'role': 'website developer', 'email': 'dev@studio.ru'},
                            {'role': 'partner', 'email': 'partner@buyer-shop.ru'},
                            {'url': 'https://payment-office.ru', 'email': 'billing@payment-office.ru'}],
               'branches': [{'name': 'Филиал Урал', 'address': {'addressLocality': 'Екатеринбург'},
                             'email': 'ural@buyer-shop.ru', 'telephone': '+73431234567'},
                            {'name': 'Чужой филиал', 'url': 'https://partner-office.ru',
                             'email': 'office@partner-office.ru'}]}
    data = {'props': {'pageProps': {'company': company,
                                  'users': [{'email': 'visitor@buyer-shop.ru'}],
                                  'vendor': {'email': 'partner@buyer-shop.ru'}}}}
    page = parse_page('<title>Покупатель</title>' + hydrated(data, script),
                      'https://buyer-shop.ru/contacts', 'Россия')
    assert page['emails'] == ['info@buyer-shop.ru', 'sales@buyer-shop.ru']
    assert page['phones'] == ['+74951234567']
    branch, = page['branches']
    assert branch['emails'] == ['ural@buyer-shop.ru']
    assert branch['phones'] == ['+73431234567']
    assert branch['region'] == 'Екатеринбург'


def test_unattributed_state_cannot_override_owner_or_execute_javascript():
    data = {'props': {'pageProps': {'company': {'name': 'Чужая компания',
            'url': 'https://payment-office.ru/', 'email': 'billing@payment-office.ru'},
            'contacts': {'email': 'unattributed@gmail.com'}}}}
    html = ('<title>Покупатель</title><p>Наша почта info@buyer-shop.ru</p>' + hydrated(data)
            + '<script>window.__INITIAL_STATE__ = makeContacts("hidden@buyer-shop.ru");</script>')
    page = parse_page(html, 'https://buyer-shop.ru/contacts', 'Россия')
    assert page['name'] == 'Покупатель'
    assert page['emails'] == ['info@buyer-shop.ru']


def test_microdata_and_meta_recover_hidden_contacts_without_branch_leakage():
    html = '''<title>Покупатель</title>
      <meta property="business:contact_data:email" content="general@buyer-shop.ru">
      <section itemscope itemtype="https://schema.org/Organization">
        <meta itemprop="name" content="Покупатель"><link itemprop="url" href="https://buyer-shop.ru/">
        <meta itemprop="email" content="sales@buyer-shop.ru">
        <meta itemprop="telephone" content="8 (495) 123-45-67">
        <section itemprop="department" itemscope itemtype="https://schema.org/LocalBusiness">
          <meta itemprop="name" content="Филиал Восток"><meta itemprop="address" content="Владивосток">
          <meta itemprop="email" content="east@buyer-shop.ru"><meta itemprop="telephone" content="+74231234567">
        </section>
      </section>
      <section itemscope itemtype="https://schema.org/Organization">
        <meta itemprop="name" content="Партнёр"><link itemprop="url" href="https://partner-office.ru/">
        <meta itemprop="email" content="office@partner-office.ru"><meta itemprop="telephone" content="+78121234567">
      </section>
      <section itemscope itemtype="https://schema.org/Person"><meta itemprop="email" content="user@buyer-shop.ru"></section>'''
    page = parse_page(html, 'https://buyer-shop.ru/contacts', 'Россия')
    assert page['emails'] == ['general@buyer-shop.ru', 'sales@buyer-shop.ru']
    assert page['phones'] == ['+74951234567']
    assert page['branches'][0]['emails'] == ['east@buyer-shop.ru']
    assert page['branches'][0]['phones'] == ['+74231234567']
    assert page['excluded_emails'] == ['east@buyer-shop.ru', 'office@partner-office.ru']


def test_owner_with_matching_name_can_use_external_mailbox():
    data = {'company': {'name': 'Покупатель', 'email': 'buyer.shop@gmail.com'}}
    html = '<title>Покупатель</title>' + hydrated(data)
    assert parse_page(html, 'https://buyer-shop.ru/contacts')['emails'] == ['buyer.shop@gmail.com']
    assert parse_page(html, 'https://2gis.ru/company')['emails'] == []


def test_conflicting_named_owner_needs_site_evidence():
    data = {'company': {'name': 'Партнёр', 'email': 'partner@buyer-shop.ru'}}
    page = parse_page('<title>Покупатель</title>' + hydrated(data), 'https://buyer-shop.ru/')
    assert page['name'] == 'Покупатель'
    assert page['emails'] == []


def test_malformed_state_url_does_not_break_visible_contacts():
    data = {'company': {'name': 'Покупатель', 'url': 'https://[broken', 'email': 'hidden@buyer-shop.ru'}}
    page = parse_page('<title>Покупатель</title><p>info@buyer-shop.ru</p>' + hydrated(data),
                      'https://buyer-shop.ru/')
    assert page['emails'] == ['info@buyer-shop.ru']


def test_crawl_reaches_second_level_contacts_and_preserves_them_on_network_failure(tmp_path, monkeypatch):
    store = Store(tmp_path / 'contacts.sqlite3')
    service = ResearchService(store, SimpleNamespace(get=lambda *_: ''))
    store.set_setting('search.page_limit', 3)
    html = {'https://buyer-shop.ru/': '<title>Покупатель</title><p>Мы печатаем книги.</p><a href="/contacts">Контакты</a>',
            'https://buyer-shop.ru/contacts': '<a href="/contacts/purchasing">Контакты отдела закупок</a>',
            'https://buyer-shop.ru/contacts/purchasing': hydrated({'company': {'name': 'Покупатель',
                'url': 'https://buyer-shop.ru/', 'email': 'orders@buyer-shop.ru', 'phone': '+74951234567'}})}
    fetched = []

    def fetch(url):
        fetched.append(url)
        if url not in html:
            raise FetchError('Временно недоступно')
        return FetchResult(url, 200, html[url].encode(), 'text/html', 'utf-8')

    monkeypatch.setattr(service.fetcher, 'fetch', fetch)
    monkeypatch.setattr(service, '_document', lambda *_args, **_kwargs: (_ for _ in ()).throw(FetchError('Нет sitemap')))
    try:
        product_id = store.ensure_product('принтер')['id']
        result = SearchResult('https://buyer-shop.ru/', 'Покупатель', country='Россия')
        service._company(product_id, result, True, lambda *_: None)
        contacts = store.query('SELECT company_id,kind,value FROM company_contacts ORDER BY kind')
        assert [(row['kind'], row['value']) for row in contacts] == [('email', 'orders@buyer-shop.ru'), ('phone', '+74951234567')]
        assert len(fetched) == 3
        service._force_refresh = True
        html.clear()
        service._company(product_id, result, True, lambda *_: None)
        assert store.query('SELECT company_id,kind,value FROM company_contacts ORDER BY kind') == contacts
    finally:
        store.close()


def test_failed_internal_pages_count_towards_the_crawl_budget(tmp_path, monkeypatch):
    store = Store(tmp_path / 'bounded.sqlite3')
    store.set_setting('search.page_limit', 3)
    service = ResearchService(store, SimpleNamespace(get=lambda *_: ''))
    urls = []
    first = '<title>Покупатель</title>' + ''.join(f'<a href="/contacts/{i}">Контакты</a>' for i in range(15))

    def fetch(url):
        urls.append(url)
        if len(urls) > 1:
            raise FetchError('Временно недоступно')
        return FetchResult(url, 200, first.encode(), 'text/html', 'utf-8')

    monkeypatch.setattr(service.fetcher, 'fetch', fetch)
    try:
        service._company(store.ensure_product('принтер')['id'], SearchResult('https://buyer-shop.ru/', country='Россия'), True, lambda *_: None)
        assert len(urls) == 3
    finally:
        store.close()
