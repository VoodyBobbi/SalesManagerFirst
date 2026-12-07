import sys
import uuid
import pytest


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Credential Manager')
def test_protected_credentials_survive_restart_and_can_be_deleted(tmp_path, monkeypatch):
    from sales_manager.storage import Secrets, Store
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    store = Store()
    secrets = Secrets(store, service='Argon.SalesManagerFirst.Tests.' + uuid.uuid4().hex)
    try:
        secrets.set('test', 'controlled-test-value')
        assert secrets.get('test') == 'controlled-test-value'
        # Reconstructing a client models opening the app again, without copying
        # credentials into the project or database.
        store.close()
        restarted = Secrets(store, service=secrets.service)
        assert restarted.get('test') == 'controlled-test-value'
        secrets.delete('test')
        assert secrets.get('test') == ''
    finally:
        secrets.delete('test')
        store.close()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows DPAPI')
def test_windows_dpapi_fallback_preserves_multiple_keys_and_overrides_a_legacy_value(tmp_path, monkeypatch):
    from keyring.backends.Windows import WinVaultKeyring, pywintypes
    from sales_manager.storage import Secrets, Store
    from sales_manager.storage.secrets import _protect

    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    service = 'Argon.SalesManagerFirst.Tests.' + uuid.uuid4().hex
    first, second = 'Тест-' + uuid.uuid4().hex, uuid.uuid4().hex
    fallback_error = pywintypes.error(8, 'CredWrite', 'Test vault unavailable')

    def fail(*args):
        raise fallback_error

    legacy = {key: value for key, value in [('tavily_key', 'legacy-value')]}
    monkeypatch.setattr(WinVaultKeyring, '_set_password', fail)
    monkeypatch.setattr(WinVaultKeyring, 'get_password', lambda self, namespace, key: legacy.get(key))
    monkeypatch.setattr(WinVaultKeyring, 'delete_password', lambda self, namespace, key: legacy.pop(key, None))
    store = Store()
    keys = Secrets(store, service=service)
    assert keys.get('tavily_key') == 'legacy-value'
    first_target, second_target = (keys._target(key) for key in ('tavily_key', 'mail_password'))
    legacy_file = keys._legacy_path(first_target)
    legacy_file.parent.mkdir()
    original = _protect(first.encode(), first_target)
    legacy_file.write_bytes(original)
    store.close()
    restarted = Secrets(store, service=service)
    keys.set('mail_password', second)
    assert restarted.get('tavily_key') == first
    assert restarted.get('mail_password') == second
    assert not legacy_file.parent.exists()
    query = 'SELECT protected FROM protected_credentials WHERE target=?'
    assert store.one(query, (first_target,))['protected'] == original
    records = store.query('SELECT protected FROM protected_credentials')
    assert len(records) == 2
    assert all(value.encode(encoding) not in record['protected'] for record in records
               for value in (first, second) for encoding in ('utf-8', 'utf-16-le'))
    damaged = store.one(query, (second_target,))['protected']
    store.execute('UPDATE protected_credentials SET protected=? WHERE target=?', (damaged, first_target))
    assert restarted.get('tavily_key') == ''
    assert 'не расшифрован' in restarted.problem('tavily_key')

    from sales_manager.storage.settings_save import apply_settings

    set_secret = restarted.set

    def failed_save(key, value):
        if key == 'mail_password' and value == 'fail':
            raise RuntimeError('controlled second write failure')
        set_secret(key, value)

    monkeypatch.setattr(restarted, 'set', failed_save)
    with pytest.raises(RuntimeError, match='controlled'):
        apply_settings(store, restarted, {'sender.name': 'Новая компания'},
                       {'tavily_key': 'replacement', 'mail_password': 'fail'})
    assert store.get_setting('sender.name') is None
    assert store.one(query, (first_target,))['protected'] == damaged and damaged != original
    assert restarted.get('tavily_key') == ''

    apply_settings(store, restarted, {'sender.name': 'Новая компания'}, {'tavily_key': 'rotated-test-key'})
    assert store.get_setting('sender.name') == 'Новая компания'
    assert not restarted.problem('tavily_key')
    assert keys.get('tavily_key') == 'rotated-test-key'
    restarted.delete('tavily_key')
    assert not keys.get('tavily_key')
    assert store.one(query, (first_target,)) is None
    assert restarted.get('mail_password') == second
    store.close()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows file sharing and DPAPI')
def test_locked_dpapi_file_allows_startup_and_unrelated_settings(tmp_path, monkeypatch, qtbot):
    import ctypes
    from ctypes import wintypes
    from sales_manager.storage import Secrets, Store
    from sales_manager.storage.settings_save import apply_settings
    from sales_manager.ui import app

    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    store = Store()
    keys = Secrets(store, service='Argon.SalesManagerFirst.Tests.' + uuid.uuid4().hex, defer_restriction=True)
    key = 'gigachat_key'
    entropy = keys._target(key)
    path = keys._legacy_path(entropy)
    from sales_manager.storage.secrets import _protect

    original = _protect(b'isolated-locked-test', entropy)
    path.parent.mkdir()
    path.write_bytes(original)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    assert handle != ctypes.c_void_p(-1).value
    try:
        assert keys.get(key) == ''
        assert 'недоступен' in keys.problem(key)
        monkeypatch.setattr(app.Window, 'check_startup_sources', lambda self: None)
        window = app.Window(store=store, secrets=keys)
        qtbot.addWidget(window)
        window.tabs.setCurrentIndex(2)
        qtbot.waitUntil(lambda: not window._credential_loading)
        assert window.giga_key.text() == '' and 'недоступен' in window.giga_key.toolTip()
        window.sender_name.setText('Новая компания')
        window.save_settings_button.click()
        assert store.get_setting('sender.name') == 'Новая компания'
        with pytest.raises(RuntimeError, match='недоступен'):
            apply_settings(store, keys, {'sender.name': 'Ошибка'}, {key: 'replacement'})
        assert store.get_setting('sender.name') == 'Новая компания'
        window.close()
    finally:
        kernel.CloseHandle(handle)
        store.close()
    assert path.read_bytes() == original
    assert keys.get(key) == 'isolated-locked-test'
    store.close()


def test_legacy_read_failure_does_not_prevent_later_credentials(monkeypatch):
    """Fault-injection only: does not touch the real Windows vault."""
    from types import ModuleType, SimpleNamespace
    from sales_manager.storage.secrets import Secrets

    written = []
    windows = ModuleType('keyring.backends.Windows')
    windows.win32cred = SimpleNamespace(CRED_PERSIST_ENTERPRISE=3, CRED_PERSIST_LOCAL_MACHINE=2,
                                       CredWrite=lambda record, flags: written.append(record))
    monkeypatch.setitem(sys.modules, 'keyring', ModuleType('keyring'))
    monkeypatch.setitem(sys.modules, 'keyring.backends', ModuleType('keyring.backends'))
    monkeypatch.setitem(sys.modules, 'keyring.backends.Windows', windows)

    class Backend:
        @staticmethod
        def _compound_name(name, service):
            return service + ':' + name

        @staticmethod
        def _read_credential(target):
            if target == 'test-service':
                raise ValueError('damaged record')
            if target.endswith(':tavily_key'):
                return {'UserName': 'tavily_key', 'Persist': 3,
                        'CredentialBlob': 'test-only'.encode('utf-16-le')}
            if target.endswith(':mail_password'):
                return {'UserName': 'mail_password', 'Persist': 3,
                        'CredentialBlob': b'abc'}
            return None

    vault = Secrets.__new__(Secrets)
    vault.service = 'test-service'
    vault.backend = Backend()
    vault.warnings = []
    vault._restrict_existing_entries()
    assert len(vault.warnings) == 1
    assert [(item['UserName'], item['CredentialBlob'], item['Persist']) for item in written] == [
        ('tavily_key', 'test-only', 2), ('mail_password', 'abc', 2)]


def test_ambiguous_plain_credential_is_preserved_instead_of_rewritten(monkeypatch):
    from types import ModuleType, SimpleNamespace
    from sales_manager.storage.secrets import Secrets

    writes = []
    windows = ModuleType('keyring.backends.Windows')
    windows.win32cred = SimpleNamespace(CRED_PERSIST_ENTERPRISE=3, CRED_PERSIST_LOCAL_MACHINE=2,
                                       CredWrite=lambda record, flags: writes.append(record))
    monkeypatch.setitem(sys.modules, 'keyring', ModuleType('keyring'))
    monkeypatch.setitem(sys.modules, 'keyring.backends', ModuleType('keyring.backends'))
    monkeypatch.setitem(sys.modules, 'keyring.backends.Windows', windows)
    vault = Secrets.__new__(Secrets)
    vault.service = 'test-service'
    vault.backend = SimpleNamespace(
        _compound_name=lambda name, service: service + ':' + name,
        _read_credential=lambda target: {'UserName': 'tavily_key', 'Persist': 3, 'CredentialBlob': b'ab'}
        if target == 'test-service' else None)
    vault.warnings = []
    vault._restrict_existing_entries()
    assert not writes
    assert vault.warnings
