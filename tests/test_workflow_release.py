"""One connected product-to-message workflow, with transport boundaries faked."""
import json
import socket
import threading
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from PySide6.QtWidgets import QWidget

from sales_manager.ai import AIService
from sales_manager.core.contacts import company_emails
from sales_manager.mail import MailService
from sales_manager.research.providers import SearchResult
from sales_manager.research.service import ResearchService
from sales_manager.storage import Store, now
from sales_manager.ui import dialogs
from sales_manager.ui.dialogs import HistoryDialog, OfferDialog
from test_mail import Inbox


@pytest.mark.parametrize('selection,fit_method', [('market', 'ai'), ('custom', 'manual')])
def test_market_to_confirmed_send_with_changed_company_email(tmp_path, qtbot, monkeypatch, selection, fit_method):
    def network_forbidden(*_args, **_kwargs):
        raise AssertionError('This workflow must not use real network or accounts')

    monkeypatch.setattr(socket, 'create_connection', network_forbidden)
    monkeypatch.setattr(socket.socket, 'connect', network_forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', network_forbidden)
    store = Store(tmp_path / 'workflow.sqlite3')
    secrets = SimpleNamespace(get=lambda key, default='': {
        'gigachat_key': 'synthetic-credential', 'mail_password': 'synthetic-app-password'}.get(key, default))
    research = ResearchService(store, secrets)
    store.set_setting('search.page_limit', 1)
    stamp = datetime.now(timezone.utc).isoformat()
    period = stamp[:7]
    goods = ['офисное кресло', 'смартфон', 'ноутбук', 'монитор', 'принтер',
             'телевизор', 'холодильник', 'пылесос', 'кофемашина', 'компьютер']
    reports, pages = [], {}
    for index, name in enumerate(goods):
        url = f'https://news{index}.ru/report'
        text = f'В России за {period} продано {20000 - index * 1000} шт. товара {name}.'
        reports.append(SearchResult(url, f'Продажи: {name}', text, 'Россия', stamp,
                                    {'provider': 'rss', 'product': name}))
        pages[url] = '<article><h1>Отчёт рынка</h1><p>' + text + '</p></article>'
    rss = SimpleNamespace(discover=lambda *_args, **_kwargs: reports, last_errors=[])
    monkeypatch.setattr(research, '_providers', lambda: {'rss': rss})
    monkeypatch.setattr(research.fetcher, 'fetch', lambda url: SimpleNamespace(url=url, text=pages[url]))

    completion_calls = []
    quote = 'Мы комплектуем учебные аудитории для университетов.'

    def completion(request):
        if request.url.path.endswith('/oauth'):
            return httpx.Response(200, json={'access_token': 'synthetic-token', 'expires_at': int(time.time()) + 1800})
        assert request.url.path.endswith('/chat/completions')
        payload = json.loads(request.content)
        card = json.loads(payload['messages'][-1]['content'])
        if 'results' in payload['response_format']['schema']['properties']:
            completion_calls.append('market')
            product_id, group = next(iter(card.items()))
            fact = group['facts'][0]
            content = {'results': [{'product_id': int(product_id), 'direction': 'unclear',
                                    'reason': 'Данных по динамике пока недостаточно.',
                                    'source_ids': [fact['source_id']], 'evidence_quote': fact['excerpt'][:72]}]}
            return httpx.Response(200, json={
                'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(content, ensure_ascii=False)}}],
                'usage': {'prompt_tokens': 200, 'completion_tokens': 100}})
        source_ids = [source['id'] for source in card['sources']]
        is_fit = 'evidence_quote' in payload['response_format']['schema']['properties']
        completion_calls.append('fit' if is_fit else 'offer')
        if not is_fit and selection == 'market':
            assert card['market_facts'] and all(fact['url'] and fact['country'] for fact in card['market_facts'])
        content = ({'status': 'FIT', 'reason': 'Гипотеза: товар может использоваться при оснащении учебных аудиторий.',
                    'source_ids': source_ids, 'evidence_quote': quote}
                   if is_fit else
                   {'subject': 'Оснащение учебных аудиторий',
                    'body': 'Предлагаем обсудить товар ' + card['product'] + ' для оснащения учебных аудиторий. '
                            'Гипотеза: такое предложение может соответствовать вашей деятельности. Уточним применимость?',
                    'reason': 'Гипотеза: оснащение учебных аудиторий.', 'source_ids': source_ids})
        return httpx.Response(200, json={
            'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(content, ensure_ascii=False)}}],
            'usage': {'prompt_tokens': 200, 'completion_tokens': 100}})

    client = httpx.Client(transport=httpx.MockTransport(completion))
    ai = AIService(store, secrets, client)
    research.ai = ai
    try:
        assert research.research_market(['Россия'])['status'] == 'complete'
        ranking = research.market_ranking(['Россия'])['rows']
        assert len(ranking) == 10
        assert {row['name'] for row in ranking} == set(goods)
        assert all(row['source_ids'] for row in ranking)
        assert any(row.get('trend', {}).get('direction') == 'unclear' for row in ranking)
        product = (next(row for row in ranking if row['name'] == 'офисное кресло') if selection == 'market'
                   else store.ensure_product('Стол для учебной аудитории'))
        pid = product['id']

        quote = f'Мы закупаем {product["name"]} для нашего предприятия.'
        url = 'https://buyer.ru/'
        pages[url] = '<title>Учебные решения</title><p>' + quote + '</p><p>old@buyer.ru</p>'
        buyer_search = Mock(return_value=[SearchResult(url, 'Учебные решения', quote, 'Россия')])
        monkeypatch.setattr(research, '_providers', lambda: {'firecrawl': SimpleNamespace(search=buyer_search, key='')})
        assert research.find_companies(pid, ['Россия'])['status'] == 'complete'
        assert buyer_search.called
        assert any(product['name'] in call.args[0] for call in buyer_search.call_args_list)
        company = store.one('SELECT * FROM companies')
        cid = company['id']
        assert company['url'] == url
        assert store.one('SELECT status FROM company_fit')['status'] == 'FIT'
        if fit_method == 'ai':
            assert ai.assess_fit(pid, cid)['status'] == 'FIT'
        else:
            store.set_company_fit_manual(pid, cid, 'FIT', 'Проверено: оснащение учебных аудиторий.')

        store.set_setting('sender.signature', 'С уважением, Аргон')
        offer = ai.generate_offer(pid, cid)
        assert offer['approved'] == 0
        assert offer['body'].endswith('С уважением, Аргон')
        assert json.loads(offer['source_ids'])
        store.execute('INSERT INTO mail_accounts(id,email,provider,imap_host,smtp_host,connected) VALUES(1,?,?,?,?,1)',
                      ('owner@sender.ru', 'manual', 'imap.sender.ru', 'smtp.sender.ru'))
        store.execute('INSERT INTO permissions(company_id,email,basis,evidence,created_at) VALUES(?,?,?,?,?)',
                      (cid, 'old@buyer.ru', 'Согласие', 'Согласие прежнего адресата', now()))
        # These writes represent the user's original recipient selection and confirmation.
        store.execute("UPDATE offers SET recipient='old@buyer.ru',approved=1 WHERE id=?", (offer['id'],))
        smtp = Mock()
        smtp.send_message.return_value = {}
        mail = MailService(store, secrets)
        monkeypatch.setattr(mail, '_smtp', Mock(return_value=smtp))
        monkeypatch.setattr(mail, '_append_sent', Mock())

        pages[url] = '<title>Учебные решения</title><p>' + quote + '</p><p>new@buyer.ru</p>'
        research._force_refresh = True
        assert research.find_companies(pid, ['Россия'], manual_url=url)['status'] == 'complete'
        assert store.one('SELECT status FROM company_fit')['status'] == 'FIT'
        assert [row['email'] for row in company_emails(store, cid)] == ['new@buyer.ru']
        assert store.one('SELECT recipient FROM offers')['recipient'] == 'old@buyer.ru'
        with pytest.raises(ValueError, match='действующий email'):
            mail.send_offer(offer['id'])
        mail._smtp.assert_not_called()

        # The user explicitly selects the replacement; it needs its own approval and permission.
        store.execute("UPDATE offers SET recipient='new@buyer.ru',approved=0 WHERE id=?", (offer['id'],))
        with pytest.raises(ValueError, match='подтвердите'):
            mail.send_offer(offer['id'], recipient='new@buyer.ru')
        store.execute('UPDATE offers SET approved=1 WHERE id=?', (offer['id'],))
        with pytest.raises(ValueError, match='основание'):
            mail.send_offer(offer['id'], recipient='new@buyer.ru')
        expected = dict(subject=offer['subject'], body=offer['body'], recipient='new@buyer.ru', sender='owner@sender.ru')
        window = QWidget()
        qtbot.addWidget(window)
        window.store, window.product_id = store, pid
        window.ai, window.secrets, window.mail = ai, secrets, mail
        window.mail_cancel, window.mail_busy = threading.Event(), False
        window.refresh_companies = Mock()

        def finish_mail():
            window.mail_busy = False

        def submit(operation, completed, **kwargs):
            # Only execution scheduling is synchronous. Preview, approval,
            # permission saving and MailService are the production entry points.
            try:
                completed(operation(lambda _: None))
            finally:
                kwargs['finished']()
            return SimpleNamespace()

        window.mail_finished, window.submit = finish_mail, submit
        preview = OfferDialog(window, cid)
        qtbot.addWidget(preview)
        assert preview.recipient == 'new@buyer.ru'
        assert preview.subject.text() == offer['subject']
        assert preview.body.toPlainText() == offer['body']
        preview.permission_basis.setText('Согласие')
        preview.permission_evidence.setText('Согласие нового адресата')
        confirmations = []

        def reject_send(*args):
            confirmations.append(args)
            return False

        monkeypatch.setattr(dialogs, 'confirm', reject_send)
        preview.send()
        smtp.send_message.assert_not_called()
        assert store.one('SELECT approved FROM offers')['approved'] == 0
        assert not store.one("SELECT email FROM permissions WHERE email='new@buyer.ru'")
        assert confirmations and 'new@buyer.ru' in confirmations[0][2]
        monkeypatch.setattr(dialogs, 'confirm', lambda *_: True)
        preview.send()
        assert preview.notice.text() == 'Отправлено'
        assert store.one('SELECT approved FROM offers')['approved'] == 1
        assert store.one("SELECT basis,evidence FROM permissions WHERE email='new@buyer.ru'") == {
            'basis': 'Согласие', 'evidence': 'Согласие нового адресата'}
        preview.numeric_timer.stop()
        preview.close()
        assert mail.send_offer(offer['id'], recipient='new@buyer.ru', expected=expected) == 'Уже отправлено'
        smtp.send_message.assert_called_once()
        sent = smtp.send_message.call_args
        assert sent.kwargs['to_addrs'] == ['new@buyer.ru']
        snapshot = store.one("SELECT * FROM mail_messages WHERE direction='outgoing'")
        delivered = sent.args[0].get_content().replace('\r\n', '\n').rstrip('\n')
        assert delivered == snapshot['delivery_body']
        assert delivered.startswith(offer['body']) and 'Чтобы отказаться от писем' in delivered
        assert (snapshot['product_id'], snapshot['company_id'], snapshot['recipient'], snapshot['body']) == (
            pid, cid, 'new@buyer.ru', offer['body'])
        assert store.one('SELECT status FROM outbound_attempts')['status'] == 'sent'
        assert store.one("SELECT email FROM permissions WHERE email='old@buyer.ru'")
        assert completion_calls.count('market') >= 1
        assert completion_calls.count('fit') == (1 if fit_method == 'ai' else 0)
        assert completion_calls.count('offer') == 1

        reply = EmailMessage()
        reply['Message-ID'] = '<workflow-reply@buyer.ru>'
        reply['In-Reply-To'] = snapshot['message_id']
        reply['From'] = snapshot['recipient']
        reply['To'] = snapshot['sender']
        reply['Subject'] = 'Готовы обсудить'
        reply['Date'] = format_datetime(datetime.now(timezone.utc))
        reply.set_content('Ответ тестового получателя.')
        monkeypatch.setattr(mail, '_imap', lambda *args: Inbox(reply.as_bytes()))
        assert mail.sync() == 'Новых ответов: 1'
        assert mail.sync() == 'Почта обновлена'
        incoming = store.query("SELECT product_id,company_id,in_reply_to,is_reply FROM mail_messages WHERE direction='incoming'")
        assert incoming == [dict(product_id=pid, company_id=cid, in_reply_to=snapshot['message_id'], is_reply=1)]
        history_before_restart = store.query('SELECT * FROM mail_messages ORDER BY id')
        store.close()
        store = Store(tmp_path / 'workflow.sqlite3')
        assert store.query('SELECT * FROM mail_messages ORDER BY id') == history_before_restart
        assert store.one('SELECT status FROM outbound_attempts')['status'] == 'sent'
        assert store.one('SELECT recipient,approved FROM offers') == {'recipient': 'new@buyer.ru', 'approved': 1}
        assert store.get_setting('sender.signature') == 'С уважением, Аргон'
        history = HistoryDialog(store, pid, cid)
        qtbot.addWidget(history)
        assert history.list.count() == 2
        outgoing_index = next(index for index in range(history.list.count())
                              if 'Отправлено' in history.list.item(index).text())
        incoming_index = next(index for index in range(history.list.count())
                              if 'Получено' in history.list.item(index).text())
        history.list.setCurrentRow(outgoing_index)
        assert snapshot['delivery_body'] in history.text.toPlainText()
        history.list.setCurrentRow(incoming_index)
        assert 'Получено' in history.list.currentItem().text()
        assert 'Ответ тестового получателя.' in history.text.toPlainText()
        history.close()
    finally:
        client.close()
        store.close()
