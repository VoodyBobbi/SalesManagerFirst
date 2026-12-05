"""Connection changes must not revive stale status or delete mail history."""
import threading

import httpx
import pytest
from shiboken6 import isValid

from sales_manager.ai import AIService
from sales_manager.storage import Store
from sales_manager.ui import app


class MemorySecrets:
    def __init__(self):
        self.values = {}

    def get(self, key, default=''):
        return self.values.get(key, default)

    def set(self, key, value):
        if value:
            self.values[key] = value
        else:
            self.values.pop(key, None)

    def delete(self, key):
        self.values.pop(key, None)


class Stub:
    def __init__(self, *args):
        pass


@pytest.fixture
def window(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(app, 'ResearchService', Stub)
    monkeypatch.setattr(app, 'MailService', Stub)
    view = app.Window(store=Store(tmp_path / 'data.sqlite3'), secrets=MemorySecrets())
    view.timer.stop()
    view.startup_mail_timer.stop()
    qtbot.addWidget(view)
    view.show()
    yield view
    qtbot.waitUntil(lambda: not isValid(view) or not view.workers, timeout=5000)
    if isValid(view):
        view.close()


@pytest.mark.parametrize('change', ['key', 'scope', 'key_back'])
@pytest.mark.parametrize('fails', [False, True])
def test_old_gigachat_response_cannot_restore_balance_after_change(window, qtbot, monkeypatch, change, fails):
    entered, release = threading.Event(), threading.Event()
    window.giga_key.setText('old-test-key')
    assert window.save_settings()
    window.store.set_setting('ai.balance', {'balance': [{'value': 123}]})
    window.store.set_setting('ai.checked_at', 'old-date')

    def request(method, path, **kwargs):
        if path == '/models':
            entered.set()
            assert release.wait(5)
            if fails:
                raise RuntimeError('ошибка прежнего подключения')
            return {'data': [{'id': 'old-model'}]}
        return {'balance': [{'value': 777}]}

    monkeypatch.setattr(window.ai, '_request', request)
    window.test_ai()
    assert entered.wait(3)
    if change in ('key', 'key_back'):
        window.giga_key.setText('new-test-key')
    else:
        window.ai_scope.setCurrentText('GIGACHAT_API_B2B')
    assert window.save_settings()
    if change == 'key_back':
        window.giga_key.setText('old-test-key')
        assert window.save_settings()
    assert window.store.get_setting('ai.balance') is None
    assert window.store.get_setting('ai.checked_at') == ''
    assert window.ai_status.text().startswith('Не работает')
    release.set()
    qtbot.waitUntil(lambda: not window.workers, timeout=5000)
    assert window.store.get_setting('ai.balance') is None
    assert window.store.get_setting('ai.checked_at') == ''
    assert window.store.get_setting('ai.models') == []
    assert 'ошибка прежнего подключения' not in window.ai_status.text()


def test_clearing_email_removes_password_and_disables_account_but_preserves_messages(window):
    window.mail_email.setText('owner@gmail.com')
    window.mail_password.setText('test-app-password')
    assert window.save_settings()
    window.store.execute('UPDATE mail_accounts SET connected=1,last_uid=123 WHERE id=1')
    window.store.execute("INSERT INTO mail_messages(message_id,direction,subject,body) VALUES(?,?,?,?)",
                         ('<saved@example.test>', 'in', 'История', 'Сохранить текст'))
    window.mail_email.clear()
    assert window.save_settings()
    assert window.store.one('SELECT email,connected FROM mail_accounts WHERE id=1') == {'email': '', 'connected': 0}
    assert window.secrets.get('mail_password') == ''
    assert window.mail_password.text() == ''
    assert window.store.one('SELECT subject,body FROM mail_messages') == {'subject': 'История', 'body': 'Сохранить текст'}


def test_clear_email_credential_failure_rolls_back_account_and_password(window, monkeypatch):
    window.mail_email.setText('owner@gmail.com')
    window.mail_password.setText('test-app-password')
    assert window.save_settings()
    window.store.execute('UPDATE mail_accounts SET connected=1,last_uid=42 WHERE id=1')
    original = window.secrets.set
    failed = [False]
    def fail_after_removal(key, value):
        original(key, value)
        if key == 'mail_password' and not value and not failed[0]:
            failed[0] = True
            raise RuntimeError('Хранилище недоступно')
    monkeypatch.setattr(window.secrets, 'set', fail_after_removal)
    monkeypatch.setattr(app.QMessageBox, 'information', lambda *args: None)
    window.mail_email.clear()
    assert not window.save_settings()
    assert window.store.one('SELECT email,connected,last_uid FROM mail_accounts') == {
        'email': 'owner@gmail.com', 'connected': 1, 'last_uid': 42}
    assert window.secrets.get('mail_password') == 'test-app-password'


def test_queued_check_with_old_generation_does_not_issue_requests(window, monkeypatch):
    window.giga_key.setText('old-test-key')
    assert window.save_settings()
    old_generation = window.store.get_setting('ai.connection_generation')
    window.giga_key.setText('new-test-key')
    assert window.save_settings()
    def unexpected(*args, **kwargs):
        raise AssertionError('Запрос прежнего подключения запущен после его замены')
    monkeypatch.setattr(window.ai, '_request', unexpected)
    assert 'прежнего подключения' in window.ai.test(expected_generation=old_generation)


def test_settings_buttons_keep_provider_and_save_actions_independent(window, qtbot, monkeypatch):
    window.tabs.setCurrentIndex(2)
    checked = []

    def test_provider(self, name, *, cancel):
        checked.append(name)
        return 'Проверка завершена'

    monkeypatch.setattr(Stub, 'test_provider', test_provider, raising=False)
    for name, button in window.source_checks.items():
        if name in window.source_keys:
            window.source_keys[name].setText('isolated-check-key')
        button.click()
        qtbot.waitUntil(lambda: not window.workers)
        assert button.isEnabled()
    assert checked == list(window.source_checks)

    window.sender_name.setText('Новая компания')
    window.giga_key.setText('isolated-gigachat-key')
    monkeypatch.setattr(window.ai, 'test', lambda **_: {
        'models': ['GigaChat-2'], 'balance': {'balance': [{'model': 'GigaChat-2', 'value': 123}]}, 'checked_at': 'now'})
    window.ai_test.click()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.ai_test.isEnabled() and window.ai_status.text() == 'Работает'
    assert '123' in window.ai_budget_status.text()
    assert window.store.get_setting('sender.name') is None
    window.store.set_setting('ai.unconfirmed_tokens', 400)
    monkeypatch.setattr(app.QInputDialog, 'getInt', lambda *args: (70, True))
    monkeypatch.setattr(app.QMessageBox, 'question', lambda *args: app.QMessageBox.StandardButton.Yes)
    window.ai_reconcile.click()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.store.get_setting('ai.unconfirmed_tokens') == 0
    assert window.store.one("SELECT input_tokens FROM usage_log WHERE operation='manual_reconciliation'")['input_tokens'] == 70
    window.save_settings_button.click()
    assert window.store.get_setting('sender.name') == 'Новая компания'


def test_domain_discovery_checks_both_secure_transports_and_declared_domain():
    from sales_manager.mail.discovery import endpoints

    xml = """<clientConfig><emailProvider><domain>brand.example</domain>
    <incomingServer type="imap"><hostname>receive.hosted.example</hostname><port>143</port>
    <socketType>STARTTLS</socketType><username>%EMAILLOCALPART%</username><authentication>plain</authentication>
    </incomingServer><outgoingServer type="smtp"><hostname>send.hosted.example</hostname><port>465</port>
    <socketType>SSL</socketType><username>%EMAILADDRESS%</username><authentication>password-cleartext</authentication>
    </outgoingServer></emailProvider></clientConfig>"""
    assert endpoints(xml, 'brand.example') == ('auto-imaplocal', 'receive.hosted.example', 143, 'send.hosted.example', 465)
    assert endpoints(xml, 'different.example') is None
    assert endpoints(xml.replace('STARTTLS', 'plain'), 'brand.example') is None


def test_mail_buttons_wire_manual_connection_folders_and_disconnect(window, qtbot, monkeypatch):
    from sales_manager.mail import MailService

    window.tabs.setCurrentIndex(2)
    links = []
    monkeypatch.setattr(app, 'open_site', links.append)
    window.mail_email.setText('owner@gmail.com')
    assert window.mail_password_link.isVisible() and window.mail_advanced.isHidden()
    window.mail_password_link.click()
    assert links == [app.GMAIL_APP_PASSWORD_URL]
    window.mail_email.setText('owner@sender.test')
    assert window.mail_password_link.isHidden() and window.mail_advanced.isHidden()
    def missing(*_):
        raise app.discovery.ConfigurationUnavailable('Настройки домена не найдены.')
    monkeypatch.setattr(app.discovery, 'discover', missing)
    monkeypatch.setattr(app, 'MailService', MailService)
    window.mail_test.click()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.mail_advanced.isVisible() and 'Настройки домена не найдены' in window.mail_status.text()
    window.imap_host.setText('imap.sender.test')
    window.smtp_host.setText('smtp.sender.test')
    window.smtp_port.setCurrentText('587')
    window.mail_password.setText('test-app-password')
    window.sender_name.setText('Черновик настроек')
    window.mail = MailService(window.store, window.secrets)
    requests = []

    def verify(values, password, cancel):
        requests.append((values, password))
        return 'Sent'

    monkeypatch.setattr(window.mail, 'verify_connection', verify)
    window.mail_test.click()
    qtbot.waitUntil(lambda: not window.workers)
    assert requests == [(('owner@sender.test', 'manual', 'imap.sender.test', 993, 'smtp.sender.test', 587),
                         'test-app-password')]
    assert window.mail_status.text() == 'Работает'
    assert window.mail_warmup.isVisible() and window.mail_disconnect.isVisible() and window.mail_folders.isVisible()
    assert window.store.get_setting('sender.name') is None

    monkeypatch.setattr(window.mail, 'list_folders', lambda cancel, replies=False:
                        [('Ответы', 'Replies')] if replies else [('Архив отправленных', 'SentArchive')])
    monkeypatch.setattr(app.QInputDialog, 'getItem', lambda *args: ('Архив отправленных', True))
    sent, replies = window.mail_folders.menu().actions()
    sent.trigger()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.store.one('SELECT sent_folder FROM mail_accounts')['sent_folder'] == 'SentArchive'

    def choose_reply(dialog):
        dialog.findChild(app.QListWidget).item(0).setCheckState(app.Qt.CheckState.Checked)
        return app.QDialog.DialogCode.Accepted

    monkeypatch.setattr(app.QDialog, 'exec', choose_reply)
    replies.trigger()
    qtbot.waitUntil(lambda: not window.workers)
    account = window.store.one('SELECT * FROM mail_accounts')
    assert window.mail.get_reply_folders(account) == ['Replies']
    window.mail_disconnect.click()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.secrets.get('mail_password') == '' and window.mail_password.text() == ''
    assert window.store.one('SELECT connected,sent_folder FROM mail_accounts') == {'connected': 0, 'sent_folder': 'SentArchive'}
    assert window.mail_status.text() == 'Не подключено' and window.mail_folders.isHidden()


@pytest.mark.parametrize(('status', 'message'), [(401, 'ключ или тип доступа'), (429, 'лимит запросов'), (500, 'ошибка сервера')])
def test_oauth_error_classification(tmp_path, status, message):
    secrets = MemorySecrets()
    secrets.set('gigachat_key', 'test-key')
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status, json={})))
    service = AIService(Store(tmp_path / 'data.sqlite3'), secrets, client)
    with pytest.raises(RuntimeError, match=message):
        service._authorize()
