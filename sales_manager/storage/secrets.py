"""Windows credentials with local DPAPI protection if the vault cannot write."""
import ctypes
import hashlib
import os
import sys
import tempfile
import threading
from ctypes import wintypes

from sales_manager.core.diagnostics import log_exception

from .store import app_data_directory


_VAULT_WRITE_UNAVAILABLE = {8, 14, 1312, 1450, 1455}


class _UnavailableCredential(RuntimeError):
    pass


class _DataBlob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def _protect(data, entropy, *, decrypt=False):
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    pointer = ctypes.POINTER(_DataBlob)
    operation.argtypes = [pointer, ctypes.c_void_p, pointer, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, pointer]
    operation.restype = wintypes.BOOL
    free = ctypes.WinDLL('kernel32').LocalFree
    free.argtypes = [wintypes.HLOCAL]
    free.restype = wintypes.HLOCAL
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    context = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
    original, purpose, output = _DataBlob(len(data), buffer), _DataBlob(len(entropy), context), _DataBlob()
    try:
        # CRYPTPROTECT_UI_FORBIDDEN, with the current Windows user as owner.
        if not operation(ctypes.byref(original), None, ctypes.byref(purpose), None, None, 1, ctypes.byref(output)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(output.data, output.size)
    finally:
        if not decrypt:
            ctypes.memset(buffer, 0, len(data))
        if output.data:
            if decrypt:
                ctypes.memset(output.data, 0, output.size)
            free(ctypes.cast(output.data, wintypes.HLOCAL))


class Secrets:
    service = 'Argon.SalesManagerFirst'
    credential_names = ('gigachat_key', 'tavily_key', 'exa_key', 'serper_key',
                         'firecrawl_key', 'jina_key', 'mail_password')

    def __init__(self, service=None, *, defer_restriction=False):
        if service:
            self.service = service
        if sys.platform != 'win32':
            raise RuntimeError('Защищённое хранилище доступно только в Windows.')
        from keyring.backends.Windows import WinVaultKeyring
        self.backend = WinVaultKeyring()
        # keyring defaults to enterprise persistence, which may roam with a
        # domain profile. Keep new/updated entries on this computer only.
        self.backend.persist = 'local machine'
        self._directory = app_data_directory() / 'credentials'
        self.warnings = []
        self._read_failures = {}
        self._restriction_pending = True
        self._initialization_lock = threading.Lock()
        if not defer_restriction:
            self.initialize()

    def initialize(self):
        if getattr(self, '_restriction_pending', False):
            with self._initialization_lock:
                if self._restriction_pending:
                    self._restrict_existing_entries()
                    self._restriction_pending = False

    def _restrict_existing_entries(self):
        """Restrict older app entries without deleting or relocating credentials.

        Read only our exact namespace and known compound targets used by keyring.
        CredWrite atomically updates the same record. Values remain in WinVault;
        no plaintext export, database migration, or new encryption is involved.
        """
        from keyring.backends.Windows import win32cred
        targets = [self.service] + [self.backend._compound_name(name, self.service)
                                   for name in self.credential_names]
        for target in targets:
            try:
                record = self.backend._read_credential(target)
                if (not record or record['UserName'] not in self.credential_names
                        or record['Persist'] != win32cred.CRED_PERSIST_ENTERPRISE):
                    continue
                updated = dict(record)
                # Prefer keyring's own decoder, preserving its legacy handling.
                # A plain mapping may be returned by another backend version.
                try:
                    value = record.value
                except AttributeError:
                    blob = record['CredentialBlob']
                    if isinstance(blob, str):
                        value = blob
                    elif isinstance(blob, (bytes, bytearray)):
                        # Without keyring's decoder, an even-length byte string
                        # may be ambiguous between UTF-8 and UTF-16. Do not
                        # rewrite an ambiguous credential or risk corruption.
                        if blob.startswith((b'\xff\xfe', b'\xfe\xff')):
                            value = bytes(blob).decode('utf-16')
                        else:
                            candidates = set()
                            for encoding in ('utf-8', 'utf-16-le'):
                                try:
                                    decoded = bytes(blob).decode(encoding)
                                    if '\x00' not in decoded:
                                        candidates.add(decoded)
                                except UnicodeError:
                                    pass
                            if len(candidates) != 1:
                                raise ValueError('Ambiguous credential encoding')
                            value = candidates.pop()
                    else:
                        raise ValueError('Unsupported credential representation')
                if not isinstance(value, str):
                    raise ValueError('Invalid credential representation')
                updated['CredentialBlob'] = value
                updated['Persist'] = win32cred.CRED_PERSIST_LOCAL_MACHINE
                win32cred.CredWrite(updated, 0)
            except Exception:
                # One legacy entry must not prevent access to all local work.
                # Keep the original entry and report this without exposing it.
                message = ('Не удалось ограничить хранение некоторых прежних ключей этим компьютером. '
                           'Ключи сохранены в Windows Credential Manager; новые ключи сохраняются локально.')
                if message not in self.warnings:
                    self.warnings.append(message)

    def get(self, key, default=''):
        try:
            value, _ = self.snapshot(key)
        except _UnavailableCredential:
            return default
        return value or default

    def problem(self, key):
        return self._read_failures.get(key, '')

    def _record_read_failure(self, key, message, error):
        if self._read_failures.get(key) != message:
            log_exception(f'Защищённое хранилище: {key} · {message}', error)
            self._read_failures[key] = message

    @staticmethod
    def _local_content(path):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise _UnavailableCredential('Файл ключа Windows недоступен. Проверьте доступ и повторите.') from error

    def snapshot(self, key):
        """Keep the encrypted local record for rollback, including corrupt data."""
        self.initialize()
        from keyring.backends.Windows import pywintypes

        path, entropy = self._local_entry(key)
        try:
            content = self._local_content(path)
            if content is None:
                try:
                    value = self.backend.get_password(self.service, key) or ''
                except (OSError, UnicodeError, pywintypes.error) as error:
                    raise _UnavailableCredential('Не удалось прочитать ключ Windows Credential Manager.') from error
            else:
                try:
                    value = _protect(content, entropy, decrypt=True).decode('utf-8')
                except (OSError, UnicodeError) as error:
                    self._record_read_failure(key, 'Файл ключа Windows не расшифрован. Введите новый ключ.', error)
                    return None, content
        except _UnavailableCredential as error:
            self._record_read_failure(key, str(error), error)
            raise
        self._read_failures.pop(key, None)
        return value, content

    def restore(self, key, snapshot):
        value, content = snapshot
        if content is None:
            self.set(key, value)
        else:
            path, _ = self._local_entry(key)
            if self._local_content(path) != content:
                self._write_local(path, content)

    def _local_entry(self, key):
        entropy = hashlib.sha256(f'{self.service}\0{key}'.encode('utf-8')).digest()
        return self._directory / (entropy.hex() + '.dpapi'), entropy

    @staticmethod
    def _write_local(path, protected):
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                temporary = file.name
                file.write(protected)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        except OSError as error:
            raise RuntimeError('Не удалось сохранить ключ в защищённом хранилище Windows.') from error
        finally:
            if temporary is not None and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError as error:
                    log_exception('Удаление временной зашифрованной записи', error)

    def set(self, key, value):
        self.initialize()
        if not value:
            self.delete(key)
            return
        path, entropy = self._local_entry(key)
        # Once present, this entry is authoritative. Updating it atomically
        # avoids reviving an older vault copy after a restart or rollback.
        if self._local_content(path) is None:
            from keyring.backends.Windows import pywintypes
            try:
                main = self.backend._read_credential(self.service)
                target = (self.service if main and main['UserName'] == key else
                          self.backend._compound_name(key, self.service))
                self.backend._set_password(target, key, value)
                self._read_failures.pop(key, None)
                return
            except (OSError, pywintypes.error) as error:
                if getattr(error, 'winerror', None) not in _VAULT_WRITE_UNAVAILABLE:
                    raise
                log_exception('Запись службой Windows Credential Manager', error)
        try:
            protected = _protect(value.encode('utf-8'), entropy)
        except OSError as error:
            raise RuntimeError('Не удалось зашифровать ключ средствами Windows.') from error
        self._write_local(path, protected)
        self._read_failures.pop(key, None)

    def delete(self, key):
        self.initialize()
        import keyring.errors
        path, _ = self._local_entry(key)
        self._local_content(path)
        try:
            self.backend.delete_password(self.service, key)
        except keyring.errors.PasswordDeleteError:
            pass
        path.unlink(missing_ok=True)
        self._read_failures.pop(key, None)
