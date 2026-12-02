import sys
import uuid
import pytest


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Credential Manager')
def test_protected_credentials_survive_restart_and_can_be_deleted(tmp_path, monkeypatch):
    from sales_manager.storage import Secrets
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    secrets = Secrets(service='Argon.SalesManagerFirst.Tests.' + uuid.uuid4().hex)
    try:
        secrets.set('test', 'controlled-test-value')
        assert secrets.get('test') == 'controlled-test-value'
        # Reconstructing a client models opening the app again, without copying
        # credentials into the project or database.
        restarted = Secrets(service=secrets.service)
        assert restarted.get('test') == 'controlled-test-value'
        secrets.delete('test')
        assert secrets.get('test') == ''
    finally:
        secrets.delete('test')


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows DPAPI')
def test_windows_dpapi_fallback_preserves_multiple_keys_and_overrides_a_legacy_value(tmp_path, monkeypatch):
    from keyring.backends.Windows import WinVaultKeyring, pywintypes
    from sales_manager.storage import Secrets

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
    keys = Secrets(service=service)
    assert keys.get('tavily_key') == 'legacy-value'
    keys.set('tavily_key', first)
    keys.set('mail_password', second)
    restarted = Secrets(service=service)
    assert restarted.get('tavily_key') == first
    assert restarted.get('mail_password') == second
    files = list((tmp_path / 'Argon' / 'SalesManagerFirst' / 'credentials').glob('*.dpapi'))
    assert len(files) == 2
    assert all(value.encode(encoding) not in file.read_bytes() for file in files
               for value in (first, second) for encoding in ('utf-8', 'utf-16-le'))
    file_for_first, _ = keys._local_entry('tavily_key')
    file_for_second, _ = keys._local_entry('mail_password')
    original = file_for_first.read_bytes()
    file_for_first.write_bytes(file_for_second.read_bytes())
    with pytest.raises(RuntimeError, match='Не удалось прочитать'):
        restarted.get('tavily_key')
    file_for_first.write_bytes(original)
    restarted.set('tavily_key', 'rotated-test-key')
    assert keys.get('tavily_key') == 'rotated-test-key'
    restarted.delete('tavily_key')
    assert not keys.get('tavily_key')
    assert not file_for_first.exists()
    assert restarted.get('mail_password') == second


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
