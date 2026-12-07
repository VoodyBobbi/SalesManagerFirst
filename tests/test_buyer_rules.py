"""Buyer rules operate on saved company passages, without web or model calls."""
import json
from threading import Event
from unittest.mock import Mock

import pytest

from sales_manager.ai import AIService
from sales_manager.mail import MailService
from sales_manager.research.fit_rules import evaluate_fit
from sales_manager.research.access import credential_hash
from sales_manager.research.normalization import buyer_segments, documented_buyer_applications, normalize_product, product_candidates
from sales_manager.research.providers import SearchResult
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store, now


def test_explaining_material_use_does_not_make_the_publisher_a_buyer():
    page = {'url': 'https://guide.example.ru/', 'source_id': 1,
            'text': 'Пшеничная мука высшего сорта используется для выпечки сдобных хлебобулочных изделий.'}
    assert evaluate_fit('мука', [page], {}, 'Россия')['status'] != 'FIT'
    page['text'] += ' Если вы видите, что в магазине муку хранят недалеко от рыбного отдела – лучше от покупки воздержаться.'
    assert evaluate_fit('мука', [page], {}, 'Россия')['status'] != 'FIT'
    page['text'] = 'На нашем предприятии мука используется для выпечки сдобных хлебобулочных изделий.'
    assert evaluate_fit('мука', [page], {}, 'Россия')['status'] == 'FIT'


@pytest.mark.parametrize(('title', 'text', 'accepted'), [
    ('Dale ceramice. Cumpără în Moldova', 'Colecțiile actuale reunesc dale ceramice pentru terase.', True),
    ('Tendințe în design', 'Colecțiile actuale reunesc dale ceramice pentru terase.', False),
    ('Despre companie', 'Comercializăm dale ceramice pentru terase.', True),
    ('Despre companie', 'Nu comercializăm dale ceramice pentru terase.', False),
    ('Despre companie', 'Clienții noștri spun: «Comercializăm dale ceramice pentru terase».', False),
])
def test_romanian_assortment_requires_company_activity(title, text, accepted):
    url = 'https://supplier.md/catalog'
    page = {'url': url, 'title': title, 'text': text, 'source_id': 1}
    result = evaluate_fit('dale ceramice', [page], {}, 'Молдова')
    assert (result['status'] == 'FIT') is accepted
    if accepted:
        fact, = result['profile']['activities']
        assert (fact['code'], fact['source_url'], fact['source_id']) == ('documented_assortment', url, 1)


def test_documented_application_requires_independent_evidence_and_owned_process():
    product = 'керамическая мембрана'
    publication = 'Керамическая мембрана используется при очистке промышленных стоков.'
    (direction, quote), = documented_buyer_applications(product, publication)
    evidence = {'application': {'direction': direction, 'quote': quote, 'source_id': 2,
                                'url': 'https://engineering.example/process'}}
    page = {'text': 'Мы осуществляем очистку промышленных стоков.',
            'url': 'https://factory.example/services', 'source_id': 1, 'organization_country': 'Россия'}
    result = evaluate_fit(product, [page], evidence, 'Россия')
    assert result['status'] == 'FIT'
    assert result['profile']['rule'] == 'documented_application'
    assert {fact['source_id'] for fact in result['profile']['activities']} >= {1, 2}
    assert evaluate_fit(product, [{**page, 'url': evidence['application']['url']}],
                        evidence, 'Россия')['status'] != 'FIT'
    assert not list(documented_buyer_applications(product, publication.replace('используется', 'не используется')))


class Keys:
    def __init__(self, key=''):
        self.key = key

    def get(self, name, default=''):
        if name == 'mail_password':
            return 'abcdefghijklmnop'
        return self.key if name == 'gigachat_key' else default


def authorize_research(store, key):
    scope = 'GIGACHAT_API_B2B'
    store.set_setting('ai.scope', scope)
    store.set_setting('ai.token_limit', 30000)
    store.set_setting('ai.research_authorization', {'key_hash': credential_hash(key), 'scope': scope})


@pytest.fixture
def research(tmp_path):
    store = Store(tmp_path / 'buyers.sqlite3')
    service = ResearchService(store, Keys())
    store.set_setting('search.page_limit', 1)
    yield service
    store.close()


def saved_page(store, text, url='https://buyer.ru/'):
    source_id = store.put_source(url, 'Профиль компании', text)
    return {'url': url, 'title': 'Компания', 'name': 'Компания', 'text': text,
            'source_id': source_id, 'emails': ['office@buyer.ru'], 'phones': [],
            'links': [], 'legal_id': ''}


def test_preliminary_search_excludes_publisher_and_checks_one_buyer_on_request(research):
    store = research.store
    pid = store.ensure_product('кофе')['id']
    media = saved_page(store, 'Публикуем новости о продаже кофе в России.', 'https://news.example/')
    buyer = saved_page(store, 'Наше кафе готовит завтраки для посетителей в России.', 'https://cafe.example/')
    buyer['name'] = 'Кафе'
    buyer['emails'] = ['hello@cafe.example']
    pages = {media['url']: media, buyer['url']: buyer}
    research._page = Mock(side_effect=lambda url, country: pages[url])
    research._company(pid, SearchResult(media['url'], country='Россия'), False, lambda _: None, preliminary=True)
    assert store.one('SELECT COUNT(*) n FROM companies')['n'] == 0
    research._company(pid, SearchResult(buyer['url'], country='Россия'), False, lambda _: None, preliminary=True)
    candidate = store.one('SELECT c.id,f.status FROM companies c JOIN company_fit f ON c.id=f.company_id')
    assert candidate['status'] == 'INSUFFICIENT_EVIDENCE'
    research._page.reset_mock()
    result = research.verify_company(pid, candidate['id'])
    assert result['status'] == 'FIT'
    assert [call.args[0] for call in research._page.call_args_list] == [buyer['url']]
    assert store.one('SELECT COUNT(*) n FROM companies')['n'] == 1


def test_ready_meals_use_food_buyer_segments_and_reject_news_only():
    segments = buyer_segments('готовая еда')
    assert any('корпоративного питания' in segment for segment in segments)
    assert any('торговая сеть' in segment for segment in segments)
    publisher = {'text': 'Мы публикуем новости о рынке готовой еды.', 'source_id': 1}
    cafe = {'text': 'Наше кафе готовит завтраки и обеды для посетителей.', 'source_id': 2}
    assert evaluate_fit('готовая еда', [publisher], {}, 'Россия')['status'] == 'INSUFFICIENT_EVIDENCE'
    assert evaluate_fit('готовая еда', [cafe], {}, 'Россия')['status'] == 'FIT'


def test_search_checks_company_pages_before_publishing_ready_buyers(research):
    from sales_manager.core.company_listing import visible_companies
    from sales_manager.research.safe_http import FetchError
    store = research.store
    pid = store.ensure_product('готовая еда')['id']
    home = saved_page(store, 'Добро пожаловать.', 'https://cafe.example/')
    home.update(name='Кафе', emails=[], links=['https://cafe.example/about'])
    about = saved_page(store, 'Наше кафе готовит обеды и ужины для посетителей.', 'https://cafe.example/about')
    about.update(name='Кафе', emails=[], phones=['+79991234567'])
    publisher = saved_page(store, 'Мы публикуем новости о готовой еде.', 'https://news.example/')
    publisher.update(name='Новости', emails=[])
    pages = {page['url']: page for page in (home, about, publisher)}
    research._page = Mock(side_effect=lambda url, country: pages[url])
    research._document = Mock(side_effect=FetchError('нет карты сайта'))
    store.set_setting('search.page_limit', 2)
    tasks = [{'phase': 'company', 'manual': False,
              'result': SearchResult(url, country='Россия').to_dict()} for url in (home['url'], publisher['url'])]
    result = research._run('companies', pid, ['Россия'], tasks, {}, lambda _: None, None)
    rows = visible_companies(store, pid, ready_only=True)
    assert result['status'] == 'complete' and len(rows) == 1
    assert rows[0]['name'] == 'Кафе' and rows[0]['phone'] == '+79991234567'
    assert not rows[0]['email'] and rows[0]['reason']
    assert any(call.args[0] == about['url'] for call in research._page.call_args_list)


def test_structured_branches_keep_own_contacts_not_shared_head_office(research):
    from sales_manager.core.company_listing import visible_companies
    from sales_manager.research.safe_http import FetchError
    store = research.store
    pid = store.ensure_product('кофе')['id']
    url = 'https://chain.ru/'
    page = saved_page(store, 'Наша сеть кафе. Общие контакты головного офиса.', url)
    page.update(name='Сеть', emails=['head@chain.ru'], phones=[], links=[])
    research._page = Mock(return_value=page)
    research._document = Mock(side_effect=FetchError('нет карты сайта'))
    tasks = []
    for number in (1, 2):
        metadata = {'provider': 'overpass', 'source_url': f'https://www.openstreetmap.org/node/{number}',
                    'tags': {'amenity': 'cafe', 'addr:city': 'Москва', 'addr:street': 'Лесная',
                             'addr:housenumber': str(number)}, 'emails': [f'branch{number}@chain.ru']}
        result = SearchResult(url, 'Сеть', 'amenity=cafe', 'Россия', metadata=metadata)
        tasks.append({'phase': 'company', 'manual': False, 'result': result.to_dict()})
    research._run('companies', pid, ['Россия'], tasks, {}, lambda _: None, None)
    rows = visible_companies(store, pid, ready_only=True)
    assert len(rows) == 2 and len({row['id'] for row in rows}) == 2
    assert {row['email'] for row in rows} == {'branch1@chain.ru', 'branch2@chain.ru'}
    assert not store.one("SELECT 1 FROM company_contacts WHERE value='head@chain.ru'")


def test_branch_verification_never_uses_headquarters_evidence(research):
    store = research.store
    pid = store.ensure_product('кофе')['id']
    cid = store.execute("INSERT INTO companies(name,url,country,branch_name,created_at) VALUES(?,?,?,?,?)",
                        ('Кафе — филиал', 'https://cafe.example/', 'Россия', 'Филиал', now()))
    store.execute("INSERT INTO company_fit(product_id,company_id,status,reason,potential) VALUES(?,?,'INSUFFICIENT_EVIDENCE','Проверить',1)", (pid, cid))
    research._page = Mock()
    with pytest.raises(ValueError, match='филиала'):
        research.verify_company(pid, cid)
    research._page.assert_not_called()


def test_offer_refresh_stops_on_new_explicit_refusal(research, monkeypatch):
    from types import SimpleNamespace
    import sales_manager.research.service as module
    store = research.store
    pid = store.ensure_product('кофе')['id']
    url = 'https://cafe.ru/'
    page = saved_page(store, 'Наше кафе готовит завтраки и обеды для посетителей.', url)
    page['name'] = 'Кафе'
    research._page = Mock(return_value=page)
    research._company(pid, SearchResult(url, country='Россия'), False, lambda _: None)
    cid = store.one('SELECT id FROM companies')['id']
    store.execute("UPDATE sources SET fetched_at='2020-01-01T00:00:00+00:00'")
    html = '<title>Кафе</title><p>Мы не закупаем кофе и не принимаем предложения по кофе.</p>'
    monkeypatch.setattr(module, 'SafeFetcher', lambda: SimpleNamespace(
        fetch=lambda requested: SimpleNamespace(url=requested, text=html)))
    with pytest.raises(ValueError, match='не подготовлено'):
        research.refresh_offer_evidence(pid, cid)


@pytest.mark.parametrize('product,text', [
    ('Офисные кресла', 'Магазин офисной мебели. Поставляем мебель для офисов по России.'),
    ('Автомобильные фильтры', 'Магазин автозапчастей. Наша компания работает в России.'),
    ('Бумажные полотенца', 'Клининговая компания. Выполняем уборку офисов и помещений в России.'),
    ('Кофе', 'Наше кафе готовит завтраки и обеды для посетителей в России.'),
])
def test_activity_relation_fits_without_product_mention(research, product, text):
    page = saved_page(research.store, text)
    assert normalize_product(product) not in product_candidates(text)
    decision = evaluate_fit(product, [page], {}, 'Россия')
    assert decision['status'] == 'FIT'
    assert not decision['potential']
    fact = decision['profile']['activities'][0]
    assert fact['source_id'] == page['source_id']
    assert fact['quote'] in research.store.one('SELECT text FROM sources WHERE id=?', (page['source_id'],))['text']
    assert 'Связь:' in decision['reason'] and 'Гипотеза:' in decision['reason']


def test_boxes_manufacturer_is_concrete_pending_candidate(research):
    page = saved_page(research.store, 'Мы производим товары для дома и поставляем продукцию магазинам России.')
    decision = evaluate_fit('Упаковочные коробки', [page], {}, 'Россия')
    assert decision['status'] == 'INSUFFICIENT_EVIDENCE' and decision['potential']
    assert decision['profile']['activities'][0]['code'] == 'manufacturer'
    assert 'упаковка' in decision['profile']['relationship']


@pytest.mark.parametrize('text', [
    'Добро пожаловать на наш сайт. Контакты и адрес в России.',
    'Мы разрабатываем сайты для магазинов офисной мебели в России.',
    'Публикуем новости рынка офисной мебели в России.',
])
def test_unknown_or_third_party_industry_is_not_confirmed_buyer(research, text):
    page = saved_page(research.store, text)
    decision = evaluate_fit('Офисные кресла', [page], {}, 'Россия')
    assert decision['status'] == 'INSUFFICIENT_EVIDENCE'
    assert not decision['potential']


def test_absent_product_not_negative_but_explicit_refusal_is(research):
    unknown = saved_page(research.store, 'Наша компания оказывает услуги в России.')
    assert evaluate_fit('Офисные кресла', [unknown], {}, 'Россия')['status'] != 'NOT_FIT'
    refusal = saved_page(research.store, 'Мы не закупаем офисные кресла и не принимаем предложения по этому направлению.')
    result = evaluate_fit('Офисные кресла', [refusal], {}, 'Россия')
    assert result['status'] == 'NOT_FIT'
    assert refusal['text'] in result['reason']


def test_country_is_not_invented_from_search_context(research):
    page = saved_page(research.store, 'Магазин офисной мебели.', url='https://buyer.example/')
    result = evaluate_fit('Офисные кресла', [page], {}, 'Россия')
    assert result['status'] == 'FIT' and result['profile']['country'] == ''


def test_customer_industries_in_furniture_catalog_not_company_activity(research):
    page = saved_page(research.store, 'Магазин офисной мебели. Мебель для гостиниц и ресторанов. '
                      'Наши клиенты — кафе. Бренды и фабрики мебели. Россия.')
    assert evaluate_fit('Офисные кресла', [page], {}, 'Россия')['status'] == 'FIT'
    coffee = evaluate_fit('Кофе', [page], {}, 'Россия')
    assert coffee['status'] == 'INSUFFICIENT_EVIDENCE' and not coffee['potential']


def test_office_queries_include_resale_wholesale_and_workplace_supply():
    segments = buyer_segments('Офисные кресла')
    assert segments == buyer_segments('офисное кресло')
    assert any('офисной мебели' in s for s in segments)
    assert any('оптов' in s for s in segments)
    assert any('оснащение' in s or 'рабочих мест' in s for s in segments)
    assert len(segments) <= 5 and len(segments) == len(set(segments))
    assert any('производитель' in s for s in buyer_segments('Упаковочные коробки'))


def test_obvious_relation_never_calls_gigachat_even_with_key(research):
    research.secrets.key = 'controlled-key'
    research.ai = Mock()
    page = saved_page(research.store, 'Клининговая компания. Уборка офисов в России.')
    research._page = lambda *args: page
    product = research.store.ensure_product('Бумажные полотенца', normalize_product('Бумажные полотенца'))
    research._company(product['id'], SearchResult(page['url'], country='Россия'), False, lambda _: None)
    row = research.store.one('SELECT * FROM company_fit')
    assert row['status'] == 'FIT'
    research.ai.assess_fit.assert_not_called()
    assert research.store.query("SELECT * FROM usage_log WHERE provider='gigachat'") == []


@pytest.mark.parametrize('mode', ['success', 'unavailable', 'invented_quote', 'no_key'])
def test_ambiguous_company_retries_a_failed_review_and_preserves_evidence(research, mode):
    research.secrets.key = '' if mode == 'no_key' else 'controlled-key'
    text = 'Мы производим товары для дома и поставляем продукцию магазинам России.'
    page = saved_page(research.store, text)
    research._page = lambda *args: page
    product = research.store.ensure_product('Упаковочные коробки', normalize_product('Упаковочные коробки'))
    ai = AIService(research.store, research.secrets)
    calls = []
    def completion(*args):
        calls.append(args)
        if mode == 'unavailable':
            raise RuntimeError('GigaChat недоступен')
        quote = 'Компания закупает коробки ежедневно.' if mode == 'invented_quote' else text
        value = {'status': 'FIT', 'reason': 'Гипотеза: упаковка подходит для отгрузки продукции.',
                 'source_ids': [page['source_id']], 'evidence_quote': quote}
        return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(value)}}]}
    ai._completion = completion
    research.ai = ai
    for _ in range(2):
        research._company(product['id'], SearchResult(page['url'], country='Россия'), False, lambda _: None)
    row = research.store.one('SELECT * FROM company_fit')
    assert len(calls) == {'no_key': 0, 'success': 1, 'unavailable': 2, 'invented_quote': 2}[mode]
    # Local rules keep manufacturing as a candidate; semantic review may
    # establish a commercial hypothesis from the saved activity quotation.
    assert row['status'] == ('FIT' if mode == 'success' else 'INSUFFICIENT_EVIDENCE')
    assert bool(row['potential']) == (mode != 'success')
    profile = json.loads(row['activity_profile'])
    assert profile['activities'][0]['quote'] == text
    assert research.store.one('SELECT COUNT(*) n FROM company_contacts')['n'] == 1
    if mode == 'success':
        ai.assess_fit(product['id'], research.store.one('SELECT id FROM companies')['id'])
        assert len(calls) == 1


def test_search_preserves_all_fit_jobs_across_recovery_and_partial_response(research):
    store = research.store
    product = store.ensure_product('Упаковочные коробки')
    text = 'Мы производим товары для дома и поставляем продукцию магазинам России.'
    tasks = []
    pages = {}
    for number in range(13):
        url = f'https://buyer{number}.example/'
        pages[url] = {**saved_page(store, text, url), 'name': f'Производитель {number}'}
        tasks.append({'phase': 'company', 'result': SearchResult(url, country='Россия').to_dict(), 'manual': True})
    research._page = lambda url, _: pages[url]
    research.secrets.key = 'test'
    authorize_research(store, research.secrets.key)
    research.ai = AIService(store, research.secrets)
    calls = []

    def complete(model, system, prompt, schema, operation):
        payload = json.loads(prompt)
        calls.append(operation)
        def value(card):
            return {'status': 'INSUFFICIENT_EVIDENCE', 'reason': 'Для оценки нужны дополнительные сведения.',
                    'source_ids': [card['sources'][0]['id']], 'evidence_quote': text}
        if operation == 'fit_batch':
            # The first API response omits one company.
            cards = payload[1:] if len(calls) == 1 else payload
            data = {'results': [{**value(card), 'slot': card['slot']} for card in cards]}
        else:
            data = value(payload)
        return {'choices': [{'message': {'content': json.dumps(data)}}]}

    research.ai._completion = complete
    def run(run_id=None):
        return research._run('companies', product['id'], ['Россия'], tasks, {}, lambda _: None, None, run_id)

    with research.automatic_recovery():
        first = run()
    assert first['status'] == 'complete_partial'
    assert first['fit_pending'] == 13 and not calls
    research.secrets.key = ''
    assert run(first['run_id'])['fit_pending'] == 13
    research.secrets.key = 'test'
    resumed = run(first['run_id'])
    assert resumed['fit_pending'] == 1 and calls == ['fit_batch', 'fit_batch', 'fit_batch', 'fit']
    assert run(first['run_id'])['status'] == 'complete'
    assert len(calls) == 5
    assert store.one("SELECT COUNT(*) n FROM job_queue WHERE status='done' AND task_key LIKE 'fit_review:%'")['n'] == 13


def test_telephone_only_buyer_remains_saved_without_email(research):
    page = saved_page(research.store, 'Магазин офисной мебели. Россия.')
    page['emails'], page['phones'] = [], ['+79991234567']
    research._page = lambda *args: page
    product = research.store.ensure_product('Офисные кресла', normalize_product('Офисные кресла'))
    research._company(product['id'], SearchResult(page['url'], country='Россия'), False, lambda _: None)
    assert research.store.one('SELECT status FROM company_fit')['status'] == 'FIT'
    assert research.store.one('SELECT kind FROM company_contacts')['kind'] == 'phone'


@pytest.mark.parametrize('interrupt', [False, True])
def test_run_rechecks_completed_queue_id_after_company_evidence_changes(research, monkeypatch, interrupt):
    store = research.store
    product = store.ensure_product('Упаковочные коробки')
    countries = ['Россия']
    url = 'https://buyer.ru/'
    result = SearchResult(url, country='Россия')
    manual_url = 'https://manual-buyer.ru/'
    quote = 'Мы производим товары для дома и поставляем их магазинам России.'
    pages = {url: saved_page(store, quote, url), manual_url: {
        **saved_page(store, 'Оптовая компания. Россия.', manual_url), 'name': 'Оптовый покупатель',
        'emails': ['office@manual-buyer.ru']}}
    monkeypatch.setattr(research, '_page', lambda page_url, _: pages[page_url])
    research._company(product['id'], result, False, lambda _: None)
    company = store.one('SELECT id FROM companies')['id']
    manual_result = SearchResult(manual_url, country='Россия')
    research._company(product['id'], manual_result, False, lambda _: None)
    manual_company = store.one('SELECT id FROM companies WHERE id<>?', (company,))['id']
    store.set_company_fit_manual(product['id'], manual_company, 'FIT', 'Подтверждено покупателем.')
    store.execute('INSERT INTO mail_accounts(id,email,provider,imap_host,smtp_host,connected) VALUES(1,?,?,?,?,1)',
                  ('owner@gmail.com', 'gmail', 'imap.gmail.com', 'smtp.gmail.com'))
    store.execute('INSERT INTO permissions(company_id,email,basis,evidence,created_at) VALUES(?,?,?,?,?)',
                  (manual_company, 'office@manual-buyer.ru', 'Согласие', 'Сохранённое согласие', now()))
    offer = store.execute('INSERT INTO offers(product_id,company_id,subject,body,approved,created_at,updated_at) VALUES(?,?,?,?,1,?,?)',
                          (product['id'], manual_company, 'Предложение', 'Подтверждённый текст', now(), now()))
    mail = MailService(store, research.secrets)
    smtp = Mock()
    smtp.send_message.return_value = {}
    monkeypatch.setattr(mail, '_smtp', lambda *_: smtp)
    assert mail.send_offer(offer) == 'Отправлено'
    with research.automatic_recovery():
        first = research._run('companies', product['id'], countries,
                              [{'phase': 'fit_review', 'company_id': company}], {}, lambda _: None, None)
    old_job = store.one('SELECT id FROM job_queue')['id']
    store.execute("UPDATE job_queue SET status='done' WHERE id=?", (old_job,))
    old_version = store.one('SELECT fit_key FROM company_fit WHERE company_id=?', (company,))['fit_key']
    pages[url] = saved_page(store, quote + ' Выпускаем собственные серии для новых торговых точек.', url)
    pages[manual_url] = {**pages[manual_url], **saved_page(store, 'Новые сведения компании. Россия.', manual_url),
        'name': 'Оптовый покупатель', 'emails': ['office@manual-buyer.ru']}
    research.secrets.key = 'test'
    authorize_research(store, research.secrets.key)
    ai = AIService(store, research.secrets)
    research.ai = ai
    calls = []

    def complete(method, path, *, json: dict):
        assert method == 'POST' and path == '/chat/completions'
        calls.append(path)
        return response(json['messages'][-1]['content'])

    def response(prompt):
        card = json.loads(prompt)
        data = {'status': 'INSUFFICIENT_EVIDENCE', 'reason': 'Нужны дополнительные сведения.',
                'source_ids': [card['sources'][0]['id']], 'evidence_quote': quote}
        return {'choices': [{'message': {'content': json.dumps(data)}}],
                'usage': {'prompt_tokens': 17, 'completion_tokens': 5}}

    monkeypatch.setattr(ai, '_request', complete)
    # Recovery intentionally avoids pre-enqueuing old cards. Enable the AI
    # separately to exercise the case where company processing reopens the ID.
    monkeypatch.setattr(research, '_queue_saved_fit_reviews', lambda *_: None)
    tasks = [{'phase': 'company', 'result': item.to_dict(), 'manual': True} for item in (result, manual_result)]
    if interrupt:
        cancel = Event()
        cancel.shutdown = True
        process_company = research._company

        def stop_after_new_evidence(product_id, found, manual, emit):
            process_company(product_id, found, manual, emit)
            if found.url == url:
                cancel.set()

        with monkeypatch.context() as stopping:
            stopping.setattr(research, '_company', stop_after_new_evidence)
            paused = research._run('companies', product['id'], countries, tasks, {}, lambda _: None, cancel, first['run_id'])
        assert paused['status'] == 'interrupted' and paused['fit_pending'] == 1 and not calls
        store.close()
        monkeypatch.setattr(research, '_research_providers', dict)
        final = research.resume_companies(first['run_id'], product['id'], countries)
    else:
        final = research._run('companies', product['id'], countries, tasks, {}, lambda _: None, None, first['run_id'])

    assert final['status'] == 'complete' and final['fit_pending'] == 0
    assert calls == ['/chat/completions'] and store.token_usage() == 22
    assert store.get_setting('ai.unconfirmed_tokens') == 0
    assert store.query("SELECT id,status FROM job_queue WHERE task_key LIKE 'fit_review:%'") == [
        {'id': old_job, 'status': 'done'}]
    assert store.one('SELECT fit_key FROM company_fit WHERE company_id=?', (company,))['fit_key'] != old_version
    assert store.one('SELECT status,reason FROM company_fit WHERE company_id=?', (manual_company,)) == {
        'status': 'FIT', 'reason': 'Подтверждено покупателем.'}
    assert mail.send_offer(offer) == 'Уже отправлено'
    assert smtp.send_message.call_count == 1
