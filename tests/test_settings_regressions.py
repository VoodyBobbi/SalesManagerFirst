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
    qtbot.waitUntil(lambda: not view._credential_loading)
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
    qtbot.waitUntil(lambda: not window._credential_saving)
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
    qtbot.waitUntil(lambda: not window._credential_saving)
    if change == 'key_back':
        window.giga_key.setText('old-test-key')
        assert window.save_settings()
        qtbot.waitUntil(lambda: not window._credential_saving)
    assert window.store.get_setting('ai.balance') is None
    assert window.store.get_setting('ai.checked_at') == ''
    assert window.ai_status.text().startswith('Не работает')
    release.set()
    qtbot.waitUntil(lambda: not window.workers, timeout=5000)
    assert window.store.get_setting('ai.balance') is None
    assert window.store.get_setting('ai.checked_at') == ''
    assert window.store.get_setting('ai.models') == []
    assert 'ошибка прежнего подключения' not in window.ai_status.text()


def test_queued_check_with_old_generation_does_not_issue_requests(window, monkeypatch, qtbot):
    window.giga_key.setText('old-test-key')
    assert window.save_settings()
    qtbot.waitUntil(lambda: not window._credential_saving)
    old_generation = window.store.get_setting('ai.connection_generation')
    window.giga_key.setText('new-test-key')
    assert window.save_settings()
    qtbot.waitUntil(lambda: not window._credential_saving)
    def unexpected(*args, **kwargs):
        raise AssertionError('Запрос прежнего подключения запущен после его замены')
    monkeypatch.setattr(window.ai, '_request', unexpected)
    assert 'прежнего подключения' in window.ai.test(expected_generation=old_generation)


def test_slow_protected_write_leaves_the_event_loop_running(window, monkeypatch, qtbot):
    from PySide6.QtCore import QTimer

    entered, release = threading.Event(), threading.Event()
    main_thread = threading.get_ident()
    original_set = window.secrets.set
    timer_fired = []

    def store_key(key, value):
        assert threading.get_ident() != main_thread
        entered.set()
        assert release.wait(5)
        original_set(key, value)

    monkeypatch.setattr(window.secrets, 'set', store_key)
    window.giga_key.setText('isolated-slow-credential')
    assert window.save_settings()
    try:
        qtbot.waitUntil(entered.is_set)
        QTimer.singleShot(10, lambda: timer_fired.append(True))
        qtbot.waitUntil(lambda: bool(timer_fired))
        assert not window.save_settings_button.isEnabled()
        assert window.secrets.get('gigachat_key') == ''
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window._credential_saving)
    assert window.save_settings_button.isEnabled()
    assert window.secrets.get('gigachat_key') == 'isolated-slow-credential'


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


def test_gmail_settings_link_connection_disconnect_and_history(window, qtbot, monkeypatch):
    from sales_manager.mail import MailService

    window.tabs.setCurrentIndex(2)
    links = []
    monkeypatch.setattr(app, 'open_site', links.append)
    assert window.mail_password_link.isVisible()
    window.mail_password_link.click()
    assert links == [app.GMAIL_APP_PASSWORD_URL]
    assert not hasattr(window, 'mail_provider') and not hasattr(window, 'mail_advanced')
    assert not hasattr(window, 'mail_folders')
    window.mail = MailService(window.store, window.secrets)
    requests = []

    def verify(values, password, cancel):
        requests.append((values, password))
        return 'Sent'

    monkeypatch.setattr(window.mail, 'verify_connection', verify)
    window.mail_email.setText('owner@sender.test')
    window.mail_password.setText('abcd efgh ijkl mnop')
    window.mail_test.click()
    assert 'Введите полный адрес Gmail' in window.mail_status.text()
    assert not requests

    window.mail_email.setText('owner@gmail.com')
    window.sender_name.setText('Черновик настроек')
    window.mail_test.click()
    qtbot.waitUntil(lambda: not window.workers)
    assert requests == [(('owner@gmail.com', 'gmail', 'imap.gmail.com', 993, 'smtp.gmail.com', 465),
                         'abcdefghijklmnop')]
    assert window.mail_status.text() == 'Работает'
    assert window.mail_disconnect.isVisible()
    assert window.secrets.get('mail_password') == 'abcdefghijklmnop'
    assert window.store.get_setting('sender.name') is None
    window.store.execute("INSERT INTO mail_messages(message_id,direction,subject,body) VALUES(?,?,?,?)",
                         ('<saved@example.test>', 'in', 'История', 'Сохранить текст'))

    window.mail_disconnect.trigger()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.secrets.get('mail_password') == '' and window.mail_password.text() == ''
    assert window.store.one('SELECT connected,sent_folder FROM mail_accounts') == {'connected': 0, 'sent_folder': 'Sent'}
    assert window.mail_status.text() == 'Не подключено' and not window.mail_disconnect.isVisible()
    assert window.store.one('SELECT subject,body FROM mail_messages') == {'subject': 'История', 'body': 'Сохранить текст'}


def test_disconnect_credential_failure_rolls_back_account_and_password(window, qtbot, monkeypatch):
    from sales_manager.mail import MailService
    from sales_manager.mail.service import gmail_account_values
    from sales_manager.storage.settings_save import apply_settings

    apply_settings(window.store, window.secrets, {}, {}, gmail_account_values('owner@gmail.com'),
                   'abcdefghijklmnop', sent_folder='Sent')
    window.store.execute('UPDATE mail_accounts SET last_uid=42')
    window.mail = MailService(window.store, window.secrets)
    original = window.secrets.set
    failed = [False]

    def fail_after_removal(key, value):
        original(key, value)
        if key == 'mail_password' and not value and not failed[0]:
            failed[0] = True
            raise RuntimeError('Хранилище недоступно')

    monkeypatch.setattr(window.secrets, 'set', fail_after_removal)
    window.disconnect_mail()
    qtbot.waitUntil(lambda: not window.workers)
    assert window.store.one('SELECT email,connected,last_uid FROM mail_accounts') == {
        'email': 'owner@gmail.com', 'connected': 1, 'last_uid': 42}
    assert window.secrets.get('mail_password') == 'abcdefghijklmnop'


@pytest.mark.parametrize(('status', 'message'), [(401, 'ключ или тип доступа'), (429, 'лимит запросов'), (500, 'ошибка сервера')])
def test_oauth_error_classification(tmp_path, status, message):
    secrets = MemorySecrets()
    secrets.set('gigachat_key', 'test-key')
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status, json={})))
    service = AIService(Store(tmp_path / 'data.sqlite3'), secrets, client)
    with pytest.raises(RuntimeError, match=message):
        service._authorize()
