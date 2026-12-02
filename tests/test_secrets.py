import sys
import uuid
import pytest


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Credential Manager')
def test_credential_manager_round_trip():
    from sales_manager.storage import Secrets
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
