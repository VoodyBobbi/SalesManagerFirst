"""TLS mail providers, durable explicit sends and incremental reply sync."""
import email
import base64
import binascii
import hashlib
import imaplib
import io
import json
import re
import smtplib
import socket
import sqlite3
import ssl
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, getaddresses, make_msgid, parseaddr, parsedate_to_datetime

import truststore
from . import oauth
from .discovery import microsoft_hosts
from sales_manager.core.diagnostics import log_exception

from sales_manager.storage import now
from sales_manager.core.contacts import (ascii_domain, company_emails, email_purpose, is_contact_email,
                                         is_service_mailbox, normalize_email, recipient_emails)
from sales_manager.core.offer_fields import MAX_SUBJECT_LENGTH
from urllib.parse import quote, urlsplit

MAX_MESSAGE_BYTES = 2_000_000
DEFAULT_DAILY_LIMIT = 20
_UNSUBSCRIBE_FOOTER = 'Чтобы отказаться от писем, ответьте «Не пишите».'
_OPT_OUT_REQUEST = re.compile(r'(?im)^ *(?:пожалуйста[ ,]+)?(?:(?:больше\s+)?не пишите\b|отпишите\b|отпишитесь\b|'
                              r'прошу отписать\b|прошу больше не писать\b|unsubscribe\b|'
                              r'please (?:unsubscribe\b|remove me\b|stop (?:emailing|writing)\b))')
_SUBJECT_PREFIX = re.compile(r'^(?:(?:re|fw|fwd|ответ|отв|пересл):\s*)+', re.I)
_QUOTE_BOUNDARY = re.compile(
    r'(?im)^[ \t]*(?:--[ \t]*$|_{5,}[ \t]*$|'
    r'(?:[-_]{2,}[ \t]*)?(?:original message|forwarded message|begin forwarded message|'
    r'исходное сообщение|первоначальное сообщение|пересылаемое сообщение|пересланное сообщение)'
    r'(?:[ \t]*[-_]{2,})?[ \t]*:?[ \t]*$|'
    r'on [^\n]{1,250}(?:\n[^\n]{1,150})? wrote:[ \t]*$|'
    r'(?:[^\n]{1,250}[ \t])?(?:написал(?:а|\(а\))?|пишет|вы писали):[ \t]*$|'
    r'(?:from|от|от кого):[^\n]{1,250}(?:\n[ \t]*){1,3}(?:sent|отправлено|дата|date|to|кому|subject|тема):)')
_QUOTE_LINE = re.compile(r'(?m)^[ \t]*>')
_MAILBOX_WIRE = re.compile(r'"(?:[^"\\\x00-\x1f\x7f]|\\["\\])*"|[^\s"{}\\\x00-\x1f\x7f]+')
_IMAP_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
_CONNECTION_SLOTS = threading.BoundedSemaphore(4)
GMAIL_APP_PASSWORD_URL = 'https://myaccount.google.com/apppasswords'
MAIL_PROVIDERS = (
    ('gmail', 'Gmail (Google)'),
    ('yandex', 'Яндекс.Почта'),
    ('manual', 'Вручную (IMAP/SMTP)'),
)


def save_offer(store, offer_id, subject, body, recipient, approved=False, *, source_ids=None, reason=None,
               only_blank=False):
    """Update a draft only while no delivery has started or completed."""
    if len(subject) > MAX_SUBJECT_LENGTH:
        raise ValueError(f'Тема письма — не больше {MAX_SUBJECT_LENGTH} символов.')
    if approved and (not subject.strip() or not body.strip()):
        raise ValueError('Введите тему и текст письма перед подтверждением отправки.')
    with store.db as connection:
        result = connection.execute('''UPDATE offers SET subject=?,body=?,recipient=?,
            approved=?,edited=1,updated_at=?,source_ids=COALESCE(?,source_ids),reason=COALESCE(?,reason)
            WHERE id=? AND (NOT ? OR (trim(subject)='' AND trim(body)='' AND approved=0 AND edited=0 AND cache_key=''))
            AND NOT EXISTS
            (SELECT 1 FROM outbound_attempts WHERE offer_id=offers.id
             AND status IN ('sending','uncertain','sent'))''',
            (subject, body, recipient, int(approved), now(), source_ids, reason, offer_id, only_blank))
        if result.rowcount != 1:
            if only_blank:
                raise ValueError('Черновик уже изменился. Откройте его заново.')
            raise ValueError('Письмо уже отправлено или его отправка проверяется. Текст сохранён в истории.')


def contact_permission(store, company_id, email):
    return store.one("SELECT * FROM permissions WHERE company_id=? AND normalize_email(email)=? "
                     "AND trim(basis)<>'' AND trim(evidence)<>'' ORDER BY id DESC LIMIT 1",
                     (company_id, normalize_email(email)))


def save_contact_permission(store, company_id, email, basis, evidence):
    email = normalize_email(email)
    basis, evidence = basis.strip(), evidence.strip()
    if not basis or not evidence:
        raise ValueError('Укажите основание и его подтверждение.')
    with store.db as db:
        db.execute('BEGIN IMMEDIATE')
        if email not in {row['email'] for row in recipient_emails(store, company_id)}:
            raise ValueError('Выберите действующий email из контактов компании.')
        if db.execute('SELECT 1 FROM opt_out WHERE normalize_email(email)=?', (email,)).fetchone():
            raise ValueError('Запрет сохранён. Для его отмены нужно новое подтверждённое согласие.')
        previous = contact_permission(store, company_id, email)
        if not previous or (previous['basis'], previous['evidence']) != (basis, evidence):
            db.execute('INSERT INTO permissions(company_id,email,basis,evidence,created_at) VALUES(?,?,?,?,?)',
                       (company_id, email, basis, evidence, now()))


def provider_settings(provider):
    """Defaults for an explicit provider selection; never rewrites a saved account."""
    hosts = {
        'gmail': ('imap.gmail.com', 'smtp.gmail.com'),
        'yandex': ('imap.yandex.ru', 'smtp.yandex.ru'),
        'manual': ('', ''),
    }
    if provider not in hosts:
        raise ValueError('Выберите Gmail, Яндекс.Почту или ручное подключение.')
    imap_host, smtp_host = hosts[provider]
    return {'imap_host': imap_host, 'imap_port': 993, 'smtp_host': smtp_host, 'smtp_port': 465}


def provider_help(provider):
    if provider == 'gmail':
        return ('Полный адрес Gmail и отдельный пароль приложения Google. '
                'Включите двухэтапную проверку и создайте пароль приложения в аккаунте Google. '
                'Если пункт недоступен, способ может быть запрещён администратором, '
                'Дополнительной защитой или настройкой только с электронными ключами. '
                'Для входа через браузер (OAuth2) оставьте поле пароля пустым.')
    if provider == 'yandex':
        return 'Включите IMAP в Яндекс.Почте и создайте отдельный пароль приложения для почты.'
    return 'Укажите IMAP 993 и SMTP 465 (SSL/TLS) или 587 (STARTTLS), адрес ящика и пароль приложения.'


def _is_gmail(account):
    return account.get('provider') == 'gmail' or (
        str(account.get('imap_host', '')).casefold() == 'imap.gmail.com' and
        str(account.get('smtp_host', '')).casefold() == 'smtp.gmail.com')


class MailAuthenticationError(RuntimeError):
    """An authentication refusal, with guidance safe to show without raw credentials."""


class SentReconciliationError(RuntimeError):
    """The Sent folder could not confirm an uncertain submission."""


class MailCancelled(RuntimeError):
    """The user cancelled an ongoing mail operation."""


class MailReviewStale(ValueError):
    """A pending review has changed since it was presented."""


class _CancellableMailRead(io.RawIOBase):
    """Poll for cancellation without exposing brief socket timeouts to BufferedReader."""

    def __init__(self, sock, check_cancelled):
        super().__init__()
        self.sock = sock
        self.check_cancelled = check_cancelled

    def readable(self):
        return True

    def readinto(self, buffer):
        # Winsock may leave a timed read blocked after another thread shuts
        # down the local socket. Bound each wait while keeping the full timeout.
        timeout = self.sock.gettimeout()
        deadline = time.monotonic() + timeout if timeout is not None else float('inf')
        try:
            while True:
                self.check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Mail server did not respond')
                self.sock.settimeout(min(0.2, remaining))
                try:
                    return self.sock.recv_into(buffer)
                except TimeoutError:
                    continue
        finally:
            self.sock.settimeout(timeout)


def offer_delivery_body(body):
    return body + ('\n' if body.endswith('\n') else '\n\n') + _UNSUBSCRIBE_FOOTER


def daily_limit(store):
    limit = store.get_setting('mail.daily_limit', DEFAULT_DAILY_LIMIT)
    return limit if type(limit) is int and 1 <= limit <= 1000 else DEFAULT_DAILY_LIMIT


def _unsubscribe_alias(account):
    local, domain = account['email'].rsplit('@', 1)
    return local.split('+', 1)[0] + '+unsubscribe@' + domain


def _unsubscribe_token(message_id):
    return hashlib.sha256(message_id.encode()).hexdigest()[:24]


def _recipient_addresses(message):
    headers = ['To', 'Cc', 'Delivered-To', 'X-Original-To']
    return {normalize_email(item[1]) for item in getaddresses(
        [value for header in headers for value in message.get_all(header, [])])}


def _authentication_message(account):
    if account.get('provider') == 'google_oauth':
        return 'Google отклонил авторизацию. Разрешите приложению доступ к почте.'
    if _is_gmail(account):
        return ('Gmail отклонил вход. Проверьте полный адрес и отдельный пароль приложения Google. '
                'Включите двухэтапную проверку; после смены пароля Google создайте новый пароль приложения. '
                'Если пароли приложений недоступны из-за политики аккаунта или Дополнительной защиты, '
                'оставьте поле пароля пустым для входа через браузер или обратитесь к администратору.')
    if account.get('provider') == 'ms_oauth':
        return 'Microsoft отклонил вход. Проверьте разрешения IMAP и SMTP AUTH для ящика.'
    return 'Сервер отклонил вход. Уточните у провайдера, нужен ли пароль приложения или разрешение на IMAP и SMTP.'


def address(value, *, allow_utf8=False):
    parsed = normalize_email(parseaddr(str(value))[1])
    if not parsed or '\r' in str(value) or '\n' in str(value):
        raise ValueError('Укажите корректный email.')
    if not allow_utf8 and not parsed.isascii():
        raise ValueError('Для подключения почты укажите email с латинскими символами до @.')
    return parsed


def message_text(message):
    body = message.get_body(preferencelist=('plain', 'html'))
    if body is None:
        return ''
    if body.get_content_type() == 'text/html':
        return _html_text(body)
    try:
        return body.get_content()[:50000]
    except (LookupError, UnicodeError):
        html = message.get_body(preferencelist=('html',))
        return _html_text(html) if html is not None else ''


def _html_text(part, *, reply_only=False):
    from bs4 import BeautifulSoup
    try:
        soup = BeautifulSoup(part.get_content(), 'html.parser')
        for tag in soup(['script', 'style', 'img', 'iframe', 'object']):
            tag.decompose()
        if reply_only:
            for tag in soup.select('blockquote, .gmail_quote, .yahoo_quoted, .moz-cite-prefix, '
                                   '.mailru-quote, .mailru_quote, [data-marker="__QUOTED_TEXT__"]'):
                tag.decompose()
            divider = soup.select_one('[id$="divRplyFwdMsg"], #replyForwardMessage, #isForwardContent')
            if divider:
                divider.insert_before('\n-----Original Message-----\n')
            for tag in soup(['div', 'p', 'li', 'tr']):
                tag.insert_before('\n')
                tag.append('\n')
            for tag in soup('br'):
                tag.replace_with('\n')
            return soup.get_text()[:50000]
        return soup.get_text(' ', strip=True)[:50000]
    except (LookupError, UnicodeError):
        return None if reply_only else ''


def is_automatic(message, *, matched_reply=False):
    auto = str(message.get('Auto-Submitted', '')).casefold().strip()
    if auto and auto != 'no':
        return True
    if str(message.get('Precedence', '')).casefold() in ('bulk', 'list', 'junk', 'auto_reply'):
        return True
    if message.get('X-Autoreply') or message.get('X-Autorespond'):
        return True
    if message.get_content_type() in ('multipart/report', 'message/delivery-status'):
        return True
    if message.get_param('report-type') in ('delivery-status', 'disposition-notification'):
        return True
    sender = parseaddr(str(message.get('From', '')))[1].casefold()
    if sender.startswith(('mailer-daemon@', 'postmaster@')) or (is_service_mailbox(sender) and not matched_reply):
        return True
    subject = str(message.get('Subject', '')).casefold()
    return bool(re.match(r'^(?:автоответ|автоматический ответ|auto(?:matic)?\s*reply|out of office|undeliverable|delivery (?:status|failure))\b', subject))


def _mailbox_name(folder):
    """Decode for comparison, keeping the original IMAP argument for commands."""
    def decode(match):
        encoded = match[1].replace(',', '/')
        if not encoded:
            return '&'
        try:
            return base64.b64decode(encoded + '=' * (-len(encoded) % 4), validate=True).decode('utf-16-be')
        except (binascii.Error, UnicodeError):
            return match[0]
    if folder.startswith('"') and folder.endswith('"'):
        folder = re.sub(r'\\(["\\])', r'\1', folder[1:-1])
    return re.sub(r'&([A-Za-z0-9+,]*)-', decode, folder) if folder.isascii() else folder


def _quote_mailbox(name):
    return '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _mailbox_argument(folder, connection):
    if not _MAILBOX_WIRE.fullmatch(folder):
        raise ValueError('Некорректное имя почтовой папки.')
    if getattr(connection, 'utf8_enabled', False) is True and '&' in folder:
        folder = _quote_mailbox(_mailbox_name(folder))
    elif not folder.startswith('"') and (not folder.isascii() or any(char in folder for char in '()%*]')):
        folder = _quote_mailbox(folder)
    return folder if folder.isascii() else folder.encode('utf-8')


class MailService:
    account_fields = ('email', 'provider', 'imap_host', 'imap_port', 'smtp_host', 'smtp_port')

    def __init__(self, store, secrets):
        self.store, self.secrets = store, secrets
        self._lock = threading.RLock()
        self._network_lock = threading.Lock()
        self._active_connections = set()
        self._oauth_cache = None
        self._cancel = None

    @contextmanager
    def _cancellable(self, cancel):
        previous = self._cancel
        if cancel is not None:
            self._cancel = cancel
        try:
            self._check_cancelled()
            yield
        finally:
            self._cancel = previous

    def _check_cancelled(self):
        if self._cancel is not None and self._cancel.is_set():
            raise MailCancelled('Работа с почтой отменена.')

    def _activate(self, connection):
        if self._cancel is not None:
            with self._network_lock:
                self._active_connections.add(connection)
            self._check_cancelled()
            sock = getattr(connection, 'sock', None)
            if isinstance(sock, socket.socket):
                if connection.file is not None:
                    connection.file.close()
                connection.file = io.BufferedReader(_CancellableMailRead(sock, self._check_cancelled))

    def cancel_network(self):
        """Wake blocked reads after the calling window has set its cancellation event."""
        with self._network_lock:
            connections = tuple(self._active_connections)
        for connection in connections:
            sock = getattr(connection, 'sock', None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


    def _authentication_refused(self, account):
        # A previously verified password can be revoked. Require an explicit
        # connection check again; do not keep advertising a working account.
        if account.get('connected'):
            self.store.execute('UPDATE mail_accounts SET connected=0,updated_at=? '
                               'WHERE id=1 AND lower(email)=? AND imap_host=? AND smtp_host=?',
                               (now(), account['email'].casefold(), account['imap_host'], account['smtp_host']))
        return MailAuthenticationError(_authentication_message(account))

    def _account(self, require_connected=False):
        account = self.store.one('SELECT * FROM mail_accounts WHERE id=1')
        if not account:
            raise ValueError('Подключите почту в настройках.')
        secret = 'mail_oauth_refresh' if account['provider'] in oauth.PROVIDERS else 'mail_password'
        return self._validate_account(account, self.secrets.get(secret), require_connected)

    @staticmethod
    def _validate_account(account, password, require_connected=False):
        account['email'] = address(account['email'])
        if account.get('provider') == 'ms_oauth' and not microsoft_hosts(account['imap_host'], account['smtp_host']):
            raise ValueError('Адрес сервера не соответствует почтовому сервису Microsoft.')
        if account.get('provider') == 'google_oauth' and (
                account['imap_host'], account['smtp_host']) != ('imap.gmail.com', 'smtp.gmail.com'):
            raise ValueError('Адрес сервера не соответствует почтовому сервису Google.')
        if not password:
            if account.get('provider') in oauth.PROVIDERS:
                raise ValueError('Подключите почту повторно через браузер.')
            if _is_gmail(account):
                raise ValueError('Добавьте отдельный пароль приложения Google в настройках почты. ' + provider_help('gmail'))
            raise ValueError('Добавьте пароль приложения для почты в настройках.')
        if _is_gmail(account):
            # Google displays app passwords in groups; pasted spaces are not part of the secret.
            password = ''.join(password.split())
            if not password:
                raise ValueError('Добавьте отдельный пароль приложения Google в настройках почты.')
        if require_connected and not account['connected']:
            raise ValueError('Проверьте подключение почты в настройках.')
        for key in ('imap_host', 'smtp_host'):
            if not re.fullmatch(r'[A-Za-z0-9.-]+', account.get(key) or ''):
                raise ValueError('Проверьте адреса почтовых серверов.')
        if int(account['imap_port']) not in (143, 993) or int(account['smtp_port']) not in (465, 587):
            raise ValueError('Поддерживаются IMAP 143/993 и SMTP 465/587 с TLS.')
        return account, password

    @staticmethod
    def _tls():
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    def _connect(self, factory, *args, **kwargs):
        if self._cancel is None:
            return factory(*args, **kwargs)
        while not _CONNECTION_SLOTS.acquire(timeout=0.1):
            self._check_cancelled()
        ready, abandoned = threading.Event(), threading.Event()
        guard, result = threading.Lock(), []

        def connect():
            try:
                connection = factory(*args, **kwargs)
            except Exception as exc:
                outcome = (None, exc)
            else:
                outcome = (connection, None)
            finally:
                _CONNECTION_SLOTS.release()
            with guard:
                if not abandoned.is_set():
                    result.append(outcome)
                    ready.set()
                    return
            if outcome[0] is not None:
                sock = getattr(outcome[0], 'sock', None)
                stream = getattr(outcome[0], 'file', None)
                try:
                    if stream is not None:
                        stream.close()
                finally:
                    if sock is not None:
                        sock.close()

        threading.Thread(target=connect, daemon=True).start()
        try:
            while not ready.wait(0.1):
                self._check_cancelled()
        except MailCancelled:
            with guard:
                if not result:
                    abandoned.set()
                    raise
        connection, error = result[0]
        if error:
            self._check_cancelled()
            raise error
        return connection

    def _oauth_payload(self, account, credential):
        if account.get('verifying'):
            access = credential
        elif (self._oauth_cache and self._oauth_cache[0] == account['email'] and credential in self._oauth_cache[1]
              and self._oauth_cache[2] > time.monotonic()):
            access = self._oauth_cache[3]
        else:
            data = oauth.tokens(account['provider'], {'grant_type': 'refresh_token', 'refresh_token': credential}, self._tls())
            access = data['access_token']
            rotated = data.get('refresh_token') or credential
            if rotated != credential and self.secrets.get('mail_oauth_refresh') == credential:
                self.secrets.set('mail_oauth_refresh', rotated)
            self._oauth_cache = (account['email'], (rotated, credential),
                                 time.monotonic() + int(data.get('expires_in', 0)) - 60, access)
        return 'user=' + account['email'] + '\x01auth=Bearer ' + access + '\x01\x01'

    def _imap(self, account, password):
        self._check_cancelled()
        starttls = int(account['imap_port']) == 143
        if starttls:
            connection = self._connect(imaplib.IMAP4, account['imap_host'], 143, timeout=30)
        else:
            connection = self._connect(imaplib.IMAP4_SSL, account['imap_host'], 993, ssl_context=self._tls(), timeout=30)
        try:
            if starttls:
                if 'STARTTLS' not in connection.capabilities:
                    raise RuntimeError('IMAP-сервер не предложил обязательное шифрование STARTTLS.')
                connection.starttls(self._tls())
            self._activate(connection)
            if account.get('provider') in oauth.PROVIDERS:
                payload = self._oauth_payload(account, password).encode()
                connection.authenticate('XOAUTH2', lambda challenge: b'' if challenge else payload)
            else:
                username = account['email'].split('@')[0] if 'imaplocal' in account.get('provider', '') else account['email']
                connection.login(username, password)
            self._check_cancelled()
            return connection
        except imaplib.IMAP4.abort:
            self._close_imap(connection)
            raise
        except imaplib.IMAP4.error:
            self._close_imap(connection)
            self._check_cancelled()
            raise self._authentication_refused(account) from None
        except Exception:
            self._close_imap(connection)
            raise

    def _smtp(self, account, password):
        connection = None
        try:
            self._check_cancelled()
            if int(account['smtp_port']) == 465:
                connection = self._connect(smtplib.SMTP_SSL, account['smtp_host'], 465, timeout=30, context=self._tls())
                self._activate(connection)
            else:
                connection = self._connect(smtplib.SMTP, account['smtp_host'], 587, timeout=30)
                self._activate(connection)
                connection.ehlo()
                self._check_cancelled()
                if not connection.has_extn('starttls'):
                    raise RuntimeError('SMTP-сервер не поддерживает защищённое соединение.')
                connection.starttls(context=self._tls())
                self._activate(connection)
            self._check_cancelled()
            connection.ehlo()
            self._check_cancelled()
            if account.get('provider') in oauth.PROVIDERS:
                payload = self._oauth_payload(account, password)
                connection.auth('XOAUTH2', lambda challenge=None: '' if challenge else payload)
            else:
                username = account['email'].split('@')[0] if 'smtplocal' in account.get('provider', '') else account['email']
                connection.login(username, password)
            self._check_cancelled()
            return connection
        except smtplib.SMTPAuthenticationError:
            self._close_smtp(connection)
            self._check_cancelled()
            raise self._authentication_refused(account) from None
        except Exception:
            self._close_smtp(connection)
            raise

    def _close_imap(self, connection):
        if connection:
            try:
                self._check_cancelled()
                connection.logout()
            except Exception:
                try:
                    connection.shutdown()
                except Exception:
                    pass
            finally:
                with self._network_lock:
                    self._active_connections.discard(connection)

    def _close_smtp(self, connection):
        if connection:
            try:
                self._check_cancelled()
                connection.quit()
            except Exception:
                try:
                    connection.close()
                except Exception:
                    pass
            finally:
                with self._network_lock:
                    self._active_connections.discard(connection)

    @staticmethod
    def _sent_folder(connection):
        return next(iter(MailService._sent_folders(connection)), '')

    @staticmethod
    def _folders(connection):
        listing = connection.list()
        if not isinstance(listing, tuple) or len(listing) != 2:
            return []
        status, rows = listing
        if status != 'OK':
            return []
        folders = []
        for row in rows or []:
            literal = None
            if isinstance(row, tuple) and len(row) == 2:
                row, literal = row
            if not isinstance(row, (bytes, str)) or (literal is not None and not isinstance(literal, bytes)):
                continue
            try:
                decoded = row.decode('utf-8') if isinstance(row, bytes) else row
                literal_name = literal.decode('utf-8') if literal is not None else ''
            except UnicodeError:
                continue
            match = re.fullmatch(r'\(([^)]*)\)\s+(?:"([^"]*)"|NIL)\s+(.+)', decoded)
            if not match:
                continue
            flags = match[1].casefold().split()
            folder = match[3].strip()
            if literal is not None and re.fullmatch(r'\{\d+\}', folder):
                folder = _quote_mailbox(literal_name)
            if '\\noselect' in flags or '\\nonexistent' in flags or not _MAILBOX_WIRE.fullmatch(folder):
                continue
            label = _mailbox_name(folder)
            leaf = label.rsplit(match[2], 1)[-1] if match[2] else label
            folders.append((folder, label, leaf.casefold(), flags))
        return folders

    @staticmethod
    def _sent_folders(connection, include_archive=False):
        sent, named, archive = [], [], []
        for folder, _, name, flags in MailService._folders(connection):
            if '\\sent' in flags:
                sent.append(folder)
            elif name in ('sent', 'sent mail', 'sent items', 'sent messages', 'отправленные',
                          'отправленные письма', 'gesendet', 'envoyés', 'éléments envoyés',
                          'enviados', 'inviata', 'posta inviata'):
                named.append(folder)
            elif include_archive and ('\\all' in flags or '\\archive' in flags or
                    name in ('all mail', 'all messages', 'archive', 'archives', 'архив', 'вся почта',
                             'tous les messages', 'alle nachrichten', 'archiv')):
                archive.append(folder)
        return list(dict.fromkeys(sent + named + archive))

    @staticmethod
    def _reply_folder_options(folders, account):
        excluded = {'\\sent', '\\drafts', '\\junk', '\\trash'}
        return [(folder, label, name, flags) for folder, label, name, flags in folders
                if name != 'inbox' and not excluded.intersection(flags)
                and (folder != account.get('sent_folder') or '\\all' in flags)]

    @staticmethod
    def get_reply_folders(account):
        try:
            stored = json.loads(account.get('reply_folders', '[]'))
        except (TypeError, ValueError):
            return []
        return ([value for value in stored if isinstance(value, str) and _MAILBOX_WIRE.fullmatch(value)]
                if isinstance(stored, list) else [])

    def list_folders(self, cancel=None, *, replies=False):
        with self._lock, self._cancellable(cancel):
            account, password = self._account(require_connected=True)
            connection = None
            try:
                connection = self._imap(account, password)
                folders = self._folders(connection)
                self._check_cancelled()
                if not folders:
                    raise RuntimeError('Почтовый сервер не вернул список доступных папок.')
                if replies:
                    return [(label, folder) for folder, label, _, _ in self._reply_folder_options(folders, account)]
                return [('Автоматически', '')] + [(label, folder) for folder, label, _, _ in folders]
            except (imaplib.IMAP4.error, OSError) as exc:
                self._check_cancelled()
                raise RuntimeError('Не удалось получить список папок. Проверьте соединение с почтой.') from exc
            finally:
                self._close_imap(connection)

    def set_sent_folder(self, folder):
        # Values come from LIST and are persisted as IMAP command arguments.
        if folder and not _MAILBOX_WIRE.fullmatch(folder):
            raise ValueError('Выберите папку из списка почтового сервера.')
        self.store.execute('UPDATE mail_accounts SET sent_folder=?,updated_at=? WHERE id=1', (folder, now()))

    def set_reply_folders(self, folders):
        if any(not _MAILBOX_WIRE.fullmatch(folder) for folder in folders):
            raise ValueError('Выберите папки из списка почтового сервера.')
        self.store.execute('UPDATE mail_accounts SET reply_folders=?,updated_at=? WHERE id=1',
                           (json.dumps(list(dict.fromkeys(folders)), ensure_ascii=False), now()))

    def test(self, cancel=None):
        with self._lock, self._cancellable(cancel):
            self.store.execute('UPDATE mail_accounts SET connected=0,updated_at=? WHERE id=1', (now(),))
            account, password = self._account()
            sent = self._probe_connection(account, password)
            self._check_cancelled()
            self.store.execute('UPDATE mail_accounts SET connected=1,sent_folder=?,updated_at=? WHERE id=1',
                               (sent, now()))
            return 'Почта подключена'

    def verify_connection(self, values, password, cancel=None):
        with self._lock, self._cancellable(cancel):
            candidate = dict(zip(self.account_fields, values), verifying=True)
            account, password = self._validate_account(candidate, password)
            previous = self.store.one('SELECT * FROM mail_accounts WHERE id=1')
            if previous and all(previous[field] == account[field] for field in self.account_fields):
                account['sent_folder'] = previous['sent_folder']
            sent = self._probe_connection(account, password)
            self._check_cancelled()
            return sent

    def _probe_connection(self, account, password):
        imap = smtp = None
        try:
            imap = self._imap(account, password)
            status, _ = imap.select(_mailbox_argument('INBOX', imap), readonly=True)
            self._check_cancelled()
            if status != 'OK':
                raise RuntimeError('Нет права читать входящие письма.')
            sent = account.get('sent_folder') or self._sent_folder(imap)
            self._check_cancelled()
            smtp = self._smtp(account, password)
            code, _ = smtp.mail(account['email'])
            self._check_cancelled()
            smtp.rset()
            if code != 250:
                raise RuntimeError('Почта не разрешает отправку от этого адреса.')
            return sent
        except (imaplib.IMAP4.error, smtplib.SMTPException, OSError) as exc:
            self._check_cancelled()
            if isinstance(exc, smtplib.SMTPAuthenticationError):
                raise MailAuthenticationError(_authentication_message(account)) from None
            server = account['smtp_host'] if imap else account['imap_host']
            if isinstance(exc, ssl.SSLError):
                reason = 'ошибка защищённого соединения или сертификата'
            elif isinstance(exc, socket.gaierror):
                reason = 'не удалось определить сетевой адрес'
            elif isinstance(exc, TimeoutError):
                reason = 'истекло время ожидания ответа'
            elif isinstance(exc, ConnectionRefusedError):
                reason = 'сервер отказал в соединении'
            elif isinstance(exc, smtplib.SMTPNotSupportedError):
                reason = 'сервер не поддерживает требуемый способ авторизации'
            else:
                reason = 'соединение прервано или сервер отклонил команду'
            raise RuntimeError(f'{server} — {reason}.') from exc
        finally:
            self._close_imap(imap)
            self._close_smtp(smtp)

    def _send_gate(self, offer_id, recipient=None, expected=None):
        account, password = self._account(require_connected=True)
        offer = self.store.one('SELECT * FROM offers WHERE id=?', (offer_id,))
        if offer and expected is not None and (offer['subject'] != expected.get('subject') or offer['body'] != expected.get('body')):
            self.store.execute('UPDATE offers SET approved=0 WHERE id=?', (offer_id,))
            raise ValueError('Текст письма изменился. Проверьте его и повторно подтвердите отправку.')
        if not offer or not offer['approved']:
            raise ValueError('Сначала проверьте и подтвердите текст письма.')
        fit = self.store.one('SELECT status FROM company_fit WHERE product_id=? AND company_id=?',
                             (offer['product_id'], offer['company_id']))
        if not fit or fit['status'] != 'FIT':
            raise ValueError('Сначала подтвердите применимость товара в карточке компании.')
        if (not offer['subject'].strip() or not offer['body'].strip()
                or len(offer['subject']) > MAX_SUBJECT_LENGTH):
            raise ValueError('Проверьте тему и текст письма.')
        if '\r' in offer['subject'] or '\n' in offer['subject']:
            raise ValueError('Тема письма должна занимать одну строку.')
        contacts = recipient_emails(self.store, offer['company_id'])
        if not contacts:
            raise ValueError('У компании нет email для отправки.')
        recipient = address(recipient if recipient is not None else (offer['recipient'] or contacts[0]['email']), allow_utf8=True)
        if offer['recipient'] and address(offer['recipient'], allow_utf8=True) != recipient:
            self.store.execute('UPDATE offers SET approved=0 WHERE id=?', (offer_id,))
            raise ValueError('Email получателя изменился. Проверьте его и повторно подтвердите отправку.')
        if recipient not in {contact['email'] for contact in contacts}:
            raise ValueError('Выберите действующий email из контактов компании.')
        if expected is not None and any(expected.get(key) != value for key, value in
                (('subject', offer['subject']), ('body', offer['body']), ('recipient', recipient), ('sender', account['email']))):
            self.store.execute('UPDATE offers SET approved=0 WHERE id=?', (offer_id,))
            raise ValueError('Текст письма или получатель изменился. Проверьте письмо и повторно подтвердите отправку.')
        if self.store.one('SELECT email FROM opt_out WHERE normalize_email(email)=?', (recipient,)):
            raise ValueError('Отправка запрещена: получатель отказался от писем.')
        permission = contact_permission(self.store, offer['company_id'], recipient)
        if not permission:
            raise ValueError('Укажите подтверждённое основание для рекламного контакта в карточке компании.')
        contact = self.store.one(
            "SELECT scope FROM company_contacts WHERE company_id=? AND kind='email' AND normalize_email(value)=?",
            (offer['company_id'], recipient))
        shared = (contact and contact['scope'] == 'hq') or email_purpose(recipient)[1] == 'Общий'
        if shared:
            duplicate = self.store.one(
                "SELECT a.id FROM outbound_attempts a JOIN mail_messages m ON m.message_id=a.message_id "
                "WHERE lower(m.sender)=? AND normalize_email(m.recipient)=? AND m.subject=? AND m.body=? "
                "AND a.status IN ('sent','sending','uncertain') AND a.offer_id<>? LIMIT 1",
                (account['email'].casefold(), recipient, offer['subject'], offer['body'], offer['id']))
            if duplicate:
                raise ValueError('Идентичное письмо на общий адрес уже отправлено или отправляется с этого ящика.')
        return account, password, offer, recipient

    def send_offer(self, offer_id, recipient=None, expected=None, cancel=None):
        """An explicit UI confirmation is required before this method is called."""
        with self._lock, self._cancellable(cancel):
            account, password, offer, recipient = self._send_gate(offer_id, recipient, expected)
            previous = self.store.query('SELECT * FROM outbound_attempts WHERE offer_id=? ORDER BY id DESC', (offer_id,))
            if any(row['status'] == 'sent' for row in previous):
                return 'Уже отправлено'
            if any(row['status'] in ('sending', 'uncertain') for row in previous):
                raise ValueError('Исход отправки проверяется. Обновите почту, не отправляйте повторно.')
            version = [offer_id, account['email'], recipient, offer['subject'], offer['body']]
            key = hashlib.sha256(json.dumps(version, ensure_ascii=False).encode()).hexdigest()
            old = self.store.one('SELECT * FROM outbound_attempts WHERE idempotency_key=?', (key,))
            if not old:
                for attempt in previous:
                    prior = self.store.one('SELECT * FROM mail_messages WHERE message_id=?', (attempt['message_id'],))
                    if prior and (prior['body'], prior['subject'], prior['sender'], prior['recipient']) == tuple(version[i] for i in (4, 3, 1, 2)):
                        old = attempt
                        break
            if old:
                if old['status'] == 'sent':
                    return 'Уже отправлено'
                if old['status'] in ('sending', 'uncertain'):
                    raise ValueError('Исход отправки проверяется. Обновите почту, не отправляйте повторно.')
                # A definitive SMTP refusal can be retried only by another explicit click.
                prior = self.store.one('SELECT * FROM mail_messages WHERE message_id=?', (old['message_id'],))
                if prior and (prior['body'] != offer['body'] or prior['subject'] != offer['subject'] or prior['sender'] != account['email'] or prior['recipient'] != recipient):
                    raise ValueError('Сохранённая попытка относится к другой версии письма.')
                message_id = old['message_id']
            else:
                message_id = make_msgid(domain=account['email'].split('@')[1])
            requires_smtputf8 = not recipient.isascii()
            msg = EmailMessage(policy=policy.SMTPUTF8 if requires_smtputf8 else policy.SMTP)
            display_name = str(self.store.get_setting('sender.name', 'Аргон')).replace('\r', '').replace('\n', '')
            msg['From'] = formataddr((display_name, account['email']))
            msg['To'] = recipient
            msg['Subject'] = offer['subject']
            msg['Date'] = format_datetime(datetime.now(timezone.utc))
            msg['Message-ID'] = message_id
            # Mailto works without a web endpoint. Only use plus addressing for
            # providers known to route the alias to this inbox.
            unsubscribe_email = (_unsubscribe_alias(account)
                                 if _is_gmail(account) or account.get('provider') == 'yandex'
                                 else account['email'])
            unsubscribe_subject = quote('unsubscribe ' + _unsubscribe_token(message_id))
            msg['List-Unsubscribe'] = f'<mailto:{quote(unsubscribe_email, safe="@+")}?subject={unsubscribe_subject}>'
            delivery_body = offer_delivery_body(offer['body'])
            msg.set_content(delivery_body)
            # Keep the mailto URL a literal ASCII header even for a long address.
            # The already encoded MIME body keeps its normal short line width.
            msg.policy = msg.policy.clone(max_line_length=998)
            timestamp = now()
            # One atomic transaction reserves the send and freezes exactly what will be sent.
            self._check_cancelled()
            with self.store.db:
                self.store.db.execute('BEGIN IMMEDIATE')
                # Another service/process may have completed a send since the
                # initial check. Recheck while holding SQLite's write lock;
                # the active-only index cannot guard a now-completed attempt.
                current = self.store.db.execute('SELECT status FROM outbound_attempts WHERE offer_id=?', (offer_id,)).fetchall()
                if any(row['status'] == 'sent' for row in current):
                    return 'Уже отправлено'
                if any(row['status'] in ('sending', 'uncertain') for row in current):
                    raise ValueError('Исход отправки проверяется. Обновите почту, не отправляйте повторно.')
                if old:
                    try:
                        cur = self.store.db.execute("UPDATE outbound_attempts SET status='sending',error='',updated_at=? WHERE id=? AND status='failed'", (timestamp, old['id']))
                    except sqlite3.IntegrityError as exc:
                        raise ValueError('Эта отправка уже обрабатывается.') from exc
                    if cur.rowcount != 1:
                        raise ValueError('Эта отправка уже обрабатывается.')
                else:
                    try:
                        self.store.db.execute('INSERT INTO outbound_attempts(offer_id,idempotency_key,message_id,recipient,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                                              (offer_id, key, message_id, recipient, 'sending', timestamp, timestamp))
                    except sqlite3.IntegrityError as exc:
                        raise ValueError('Эта отправка уже обрабатывается.') from exc
                self.store.db.execute('INSERT OR IGNORE INTO mail_messages(product_id,company_id,message_id,direction,sender,recipient,subject,body,sent_at,delivery_body) VALUES(?,?,?,?,?,?,?,?,?,?)',
                                      (offer['product_id'], offer['company_id'], message_id, 'outgoing',
                                       account['email'], recipient, offer['subject'], offer['body'], timestamp, delivery_body))
                if old:
                    self.store.db.execute('UPDATE mail_messages SET sent_at=?,delivery_body=? WHERE message_id=?',
                                          (timestamp, delivery_body, message_id))
            smtp = None
            submitted = False
            try:
                smtp = self._smtp(account, password)
                if requires_smtputf8:
                    smtp.ehlo_or_helo_if_needed()
                    if not smtp.has_extn('smtputf8'):
                        raise ValueError('SMTP-сервер не поддерживает SMTPUTF8 для адреса получателя. Выберите другой адрес.')
                # Check permission again immediately before DATA.
                current_account, _, current_offer, current_recipient = self._send_gate(offer_id, recipient, expected)
                if current_account['email'] != account['email'] or current_recipient != recipient or current_offer['subject'] != offer['subject'] or current_offer['body'] != offer['body']:
                    self.store.execute('UPDATE offers SET approved=0 WHERE id=?', (offer_id,))
                    raise ValueError('Текст письма изменился. Проверьте его и повторно подтвердите отправку.')
                self._check_cancelled()
                submitted = True
                refused = smtp.send_message(msg, from_addr=account['email'], to_addrs=[recipient])
                if refused:
                    raise smtplib.SMTPRecipientsRefused(refused)
                self.store.execute("UPDATE outbound_attempts SET status='sent',updated_at=? WHERE message_id=?", (now(), message_id))
            except MailAuthenticationError as exc:
                self.store.execute("UPDATE outbound_attempts SET status='failed',error=?,updated_at=? WHERE message_id=?",
                                   (str(exc), now(), message_id))
                raise
            except ValueError as exc:
                if submitted:
                    error = 'Исход отправки неизвестен. Обновите почту для проверки.'
                    self.store.execute("UPDATE outbound_attempts SET status='uncertain',error=?,updated_at=? WHERE message_id=?", (error, now(), message_id))
                    raise RuntimeError(error) from exc
                self.store.execute("UPDATE outbound_attempts SET status='failed',error=?,updated_at=? WHERE message_id=?",
                                   (str(exc), now(), message_id))
                raise
            except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError, smtplib.SMTPAuthenticationError, smtplib.SMTPNotSupportedError) as exc:
                error = ('Почтовый сервер отклонил email получателя. Проверьте адрес.' if isinstance(exc, smtplib.SMTPRecipientsRefused)
                         else 'Почтовый сервер отклонил адрес отправителя.' if isinstance(exc, smtplib.SMTPSenderRefused)
                         else 'Почтовый сервер отклонил письмо. Проверьте текст и ограничения почты.')
                self.store.execute("UPDATE outbound_attempts SET status='failed',error=?,updated_at=? WHERE message_id=?",
                                   (error, now(), message_id))
                raise RuntimeError(error) from exc
            except Exception as exc:
                status = 'uncertain' if submitted else 'failed'
                error = ('Исход отправки неизвестен. Обновите почту для проверки.' if submitted else
                         str(exc) if isinstance(exc, MailCancelled) else
                         'Не удалось подключиться к почтовому серверу. Проверьте интернет и настройки почты.'
                         if isinstance(exc, (OSError, smtplib.SMTPException)) else
                         'Ошибка подготовки письма. Черновик сохранён; проверьте его перед повторной отправкой.')
                self.store.execute('UPDATE outbound_attempts SET status=?,error=?,updated_at=? WHERE message_id=?',
                                   (status, error, now(), message_id))
                if not submitted:
                    self._check_cancelled()
                raise RuntimeError(error) from exc
            finally:
                self._close_smtp(smtp)
            try:
                self.store.audit('mail.accepted')
            except Exception as exc:
                log_exception('Журнал подтверждённой отправки', exc)
            # SMTP success remains success even if saving the sent copy fails.
            self._append_sent(account, password, msg)
            return 'Отправлено'

    def _append_sent(self, account, password, message):
        connection = None
        try:
            connection = self._imap(account, password)
            can_append = not message.policy.utf8
            if message.policy.utf8 and {'UTF8=ACCEPT', 'UTF8=ONLY'}.intersection(connection.capabilities):
                status, _ = connection.enable('UTF8=ACCEPT')
                can_append = status == 'OK'
            folder = account.get('sent_folder') or self._sent_folder(connection)
            if folder:
                if not self._find_message(connection, folder, message['Message-ID'], self._check_cancelled):
                    self._check_cancelled()
                    if not can_append:
                        raise SentReconciliationError('IMAP-сервер не принимает копии писем с адресами UTF-8.')
                    status, _ = connection.append(_mailbox_argument(folder, connection), '\\Seen',
                                                  imaplib.Time2Internaldate(time.time()), message.as_bytes())
                    if status != 'OK':
                        raise SentReconciliationError('Сервер отклонил сохранение копии письма.')
            else:
                raise SentReconciliationError('Папка отправленных не найдена.')
        except MailCancelled:
            return
        except Exception as exc:
            if self._cancel is None or not self._cancel.is_set():
                log_exception('Сохранение копии отправленного письма', exc)
                try:
                    self.store.audit('mail.sent_copy_pending')
                except Exception as audit_error:
                    log_exception('Журнал сохранения копии письма', audit_error)
        finally:
            self._close_imap(connection)

    @staticmethod
    def _find_message(connection, folder, message_id, check_cancelled=None):
        if check_cancelled:
            check_cancelled()
        try:
            status, _ = connection.select(_mailbox_argument(folder, connection), readonly=True)
        except imaplib.IMAP4.abort:
            raise
        except (imaplib.IMAP4.error, ValueError) as exc:
            raise SentReconciliationError('Не удалось открыть папку отправленных для проверки копии.') from exc
        if check_cancelled:
            check_cancelled()
        if status != 'OK':
            raise SentReconciliationError('Не удалось открыть папку отправленных для проверки копии.')
        status, result = connection.uid('search', None, 'HEADER', 'Message-ID', '"' + message_id.replace('"', '') + '"')
        if check_cancelled:
            check_cancelled()
        if status != 'OK' or not result or not isinstance(result[0], bytes):
            raise SentReconciliationError('Не удалось проверить копию в отправленных.')
        # Confirm the full Message-ID header, not just a substring search.
        unreadable = False
        for uid in result[0].split():
            state, data = connection.uid('fetch', uid, '(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])')
            if check_cancelled:
                check_cancelled()
            if state != 'OK':
                unreadable = True
                continue
            raw = next((item[1] for item in data or [] if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes)), None)
            if not raw:
                unreadable = True
                continue
            parsed = email.message_from_bytes(raw, policy=policy.default)
            found_id = str(parsed.get('Message-ID', '')).strip()
            if not found_id:
                unreadable = True
                continue
            if found_id == message_id:
                return True
        if unreadable:
            raise SentReconciliationError('Не удалось прочитать все заголовки отправленных писем.')
        return False

    def reconcile(self, cancel=None):
        with self._lock, self._cancellable(cancel):
            account, password = self._account(require_connected=True)
            attempts = self.store.query(
                "SELECT a.* FROM outbound_attempts a JOIN mail_messages m ON m.message_id=a.message_id WHERE a.status='uncertain' AND m.sender=?",
                (account['email'],))
            if not attempts:
                return 'Отправки проверены'
            connection = None
            found = 0
            try:
                connection = self._imap(account, password)
                preferred = account.get('sent_folder')
                fallback = None
                unchecked = 0
                for attempt in attempts:
                    checked = False
                    if preferred:
                        try:
                            confirmed = self._find_message(connection, preferred, attempt['message_id'], self._check_cancelled)
                            checked = True
                            if confirmed:
                                self._check_cancelled()
                                found += self._confirm_attempt(attempt['id'])
                                continue
                        except SentReconciliationError:
                            pass
                    if fallback is None:
                        self._check_cancelled()
                        fallback = [folder for folder in self._sent_folders(connection, include_archive=True) if folder != preferred]
                        self._check_cancelled()
                    for folder in fallback:
                        try:
                            confirmed = self._find_message(connection, folder, attempt['message_id'], self._check_cancelled)
                            checked = True
                        except SentReconciliationError:
                            continue
                        if confirmed:
                            self._check_cancelled()
                            found += self._confirm_attempt(attempt['id'])
                            break
                    unchecked += not checked
                if unchecked == len(attempts):
                    raise SentReconciliationError('Не удалось проверить папки отправленных. Проверьте выбранную папку в настройках почты.')
                result = 'Подтверждено отправок: ' + str(found)
                return result + (f'. Не удалось проверить отправок: {unchecked}.' if unchecked else '')
            except (imaplib.IMAP4.error, OSError) as exc:
                self._check_cancelled()
                raise SentReconciliationError('Не удалось проверить отправленные письма.') from exc
            finally:
                self._close_imap(connection)

    def _confirm_attempt(self, attempt_id):
        with self.store.db as db:
            return db.execute("UPDATE outbound_attempts SET status='sent',error='',updated_at=? "
                              "WHERE id=? AND status='uncertain'", (now(), attempt_id)).rowcount

    def confirm_not_sent(self, offer_id, attempt_id, updated_at):
        """Record explicit user verification and unlock the draft for a new confirmation."""
        timestamp = now()
        with self._lock, self.store.db as db:
            result = db.execute("UPDATE outbound_attempts SET status='failed',error=?,updated_at=? "
                                "WHERE id=? AND offer_id=? AND status='uncertain' AND updated_at=?",
                                ('Пользователь подтвердил отсутствие отправки.', timestamp, attempt_id, offer_id, updated_at))
            if result.rowcount != 1:
                raise ValueError('Статус отправки изменился. Обновите письмо.')
            db.execute('UPDATE offers SET approved=0,updated_at=? WHERE id=?', (timestamp, offer_id))
            db.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)',
                       ('mail.user_confirmed_not_sent', str(attempt_id), timestamp))

    def _match_reply(self, message, account):
        peer = normalize_email(parseaddr(str(message.get('From', '')))[1])
        if not peer or peer == account['email']:
            return None
        parent = self._reply_parent(message, account)
        return parent if parent and self._company_peer(peer, parent) else None

    def _known_reply_parent(self, identifier, mailbox):
        return self.store.one("""SELECT m.* FROM mail_messages m
            LEFT JOIN outbound_attempts a ON a.message_id=m.message_id
            WHERE m.message_id=? AND ((m.direction='outgoing' AND lower(m.sender)=? AND a.status IN ('sent','uncertain'))
            OR (m.direction='incoming' AND lower(m.recipient)=? AND m.is_reply=1))""",
            (identifier, mailbox, mailbox))

    def _reply_parent(self, message, account, *, entire_chain=False):
        if account['email'] not in _recipient_addresses(message):
            return None
        # The immediate parent wins over older References, including parents that
        # are already matched inbound messages in the same product workspace.
        parents = re.findall(r'<[^<>\s]+>', str(message.get('In-Reply-To', '')))
        references = re.findall(r'<[^<>\s]+>', str(message.get('References', '')))
        mailbox = normalize_email(account['email'])
        direct = [row for identifier in dict.fromkeys(reversed(parents))
                  if (row := self._known_reply_parent(identifier, mailbox))]
        candidates = direct
        if entire_chain or not direct:
            candidates = direct + [row for identifier in dict.fromkeys(reversed(references)) if identifier not in parents
                                   and (row := self._known_reply_parent(identifier, mailbox))]
        if not candidates or len({(row['product_id'], row['company_id']) for row in candidates}) != 1:
            return None
        return candidates[0]

    def pending_reply_reviews(self):
        return self.store.query("""SELECT r.message_id,r.sender,r.subject,r.sent_at,p.name AS product,c.name AS company
            FROM mail_reply_reviews r JOIN products p ON p.id=r.product_id JOIN companies c ON c.id=r.company_id
            JOIN mail_accounts a ON a.id=1 AND a.connected=1 AND lower(a.email)=r.mailbox
                AND lower(a.imap_host)=r.imap_host AND a.imap_port=r.imap_port
            WHERE r.dismissed=0 AND NOT EXISTS (SELECT 1 FROM mail_messages m WHERE m.message_id=r.message_id)
            ORDER BY r.sent_at, r.message_id""")

    def resolve_reply_review(self, message_id, confirmed):
        with self._lock, self.store.db as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT r.* FROM mail_reply_reviews r JOIN mail_accounts a
                ON a.id=1 AND a.connected=1 AND lower(a.email)=r.mailbox
                AND lower(a.imap_host)=r.imap_host AND a.imap_port=r.imap_port
                WHERE r.message_id=? AND r.dismissed=0""", (message_id,)).fetchone()
            if row is None:
                raise MailReviewStale('Письмо уже проверено или относится к другому ящику.')
            if db.execute('SELECT 1 FROM mail_messages WHERE message_id=?', (message_id,)).fetchone():
                db.execute('DELETE FROM mail_reply_reviews WHERE message_id=?', (message_id,))
                return False
            if not confirmed:
                db.execute("UPDATE mail_reply_reviews SET dismissed=1,sender='',subject='' WHERE message_id=?", (message_id,))
                return False
            parent = self._known_reply_parent(row['parent_id'], row['mailbox'])
            if not parent or (parent['product_id'], parent['company_id']) != (row['product_id'], row['company_id']):
                raise MailReviewStale('Цепочка письма изменилась. Проверьте ответ в почтовом ящике.')
            inserted = db.execute("""INSERT OR IGNORE INTO mail_messages(product_id,company_id,message_id,in_reply_to,
                direction,sender,recipient,subject,body,sent_at,is_reply) VALUES(?,?,?,?,'incoming',?,?,?,'',?,1)""",
                (row['product_id'], row['company_id'], message_id, row['parent_id'], row['sender'], row['mailbox'],
                 row['subject'], row['sent_at']))
            db.execute('DELETE FROM mail_reply_reviews WHERE message_id=?', (message_id,))
            return bool(inserted.rowcount)

    def _company_peer(self, peer, parent):
        if not is_contact_email(peer):
            return False
        original = parent['recipient'] if parent['direction'] == 'outgoing' else parent['sender']
        if peer == normalize_email(original):
            return True
        contacts = {row['email'] for row in company_emails(self.store, parent['company_id'])}
        if peer in contacts:
            return True
        company = self.store.one('SELECT domain,url FROM companies WHERE id=?', (parent['company_id'],)) or {}
        domains = {ascii_domain(host).removeprefix('www.') for host in (
            original.rsplit('@', 1)[-1], company.get('domain') or '',
            urlsplit(company.get('url') or '').hostname or '')}
        shared = {'gmail.com', 'googlemail.com', 'yandex.ru', 'yandex.com', 'ya.ru', 'mail.ru', 'bk.ru',
                  'list.ru', 'inbox.ru', 'outlook.com', 'hotmail.com', 'yahoo.com', 'rambler.ru', 'icloud.com', 'proton.me', 'protonmail.com'}
        peer_domain = peer.rsplit('@', 1)[-1]
        return any(domain and not any(domain == host or domain.endswith('.' + host) for host in shared)
                   and (peer_domain == domain or peer_domain.endswith('.' + domain)) for domain in domains)

    def _automatic_opt_out(self, message, account, message_id):
        peer = normalize_email(parseaddr(str(message.get('From', '')))[1])
        if not peer or is_automatic(message):
            return False
        recipients = _recipient_addresses(message)
        direct = _unsubscribe_alias(account) in recipients
        encoded = re.fullmatch(r'unsubscribe ([0-9a-f]{24})',
                               str(message.get('Subject', '')).strip().casefold())
        if not direct and not (encoded and account['email'] in recipients):
            return False
        outbound = self.store.query("""
            SELECT m.message_id FROM mail_messages m JOIN outbound_attempts a ON a.message_id=m.message_id
            WHERE m.direction='outgoing' AND lower(m.sender)=? AND normalize_email(m.recipient)=?
              AND a.status IN ('sent','uncertain')
        """, (account['email'], peer))
        if not outbound or (encoded and not any(_unsubscribe_token(row['message_id']) == encoded[1]
                                                for row in outbound)):
            return False
        self._check_cancelled()
        with self.store.db as db:
            logged = db.execute('INSERT OR IGNORE INTO mail_opt_out_requests(message_id) VALUES(?)', (message_id,))
            if logged.rowcount != 1:
                return False
            return self._record_opt_out(db, peer, 'Запрос на отписку по почте', 'mail.opt_out_received')

    @staticmethod
    def _record_opt_out(db, peer, reason, event):
        timestamp = now()
        inserted = db.execute('INSERT OR IGNORE INTO opt_out(email,reason,created_at) VALUES(?,?,?)',
                              (peer, reason, timestamp))
        if inserted.rowcount:
            db.execute('INSERT INTO audit_events(event,details,created_at) VALUES(?,?,?)',
                       (event, peer, timestamp))
        return bool(inserted.rowcount)

    def pending_opt_outs(self):
        return self.store.query("SELECT id,sender,subject,body FROM mail_messages "
                                "WHERE direction='incoming' AND opt_out_review=1 ORDER BY id")

    def resolve_opt_out(self, message_id, confirmed):
        with self.store.db as db:
            result = db.execute("UPDATE mail_messages SET opt_out_review=2 "
                                "WHERE direction='incoming' AND opt_out_review=1 AND id=? RETURNING sender",
                                (message_id,)).fetchone()
            if result is None:
                raise MailReviewStale('Этот запрос на отписку уже проверен или больше недоступен.')
            if confirmed:
                self._record_opt_out(db, result[0], 'Отказ по письму подтверждён пользователем',
                                     'mail.opt_out_confirmed')

    @staticmethod
    def _opt_out_request(message, body):
        subject = str(message.get('Subject', '')).strip()
        original_subject = _SUBJECT_PREFIX.sub('', subject)
        html = message.get_body(preferencelist=('html',)) if body else None
        if html is not None:
            # Inspect the structured MIME alternative even when plain text
            # is preferred for the saved conversation history.
            new_text = _html_text(html, reply_only=True)
            if new_text is not None:
                body = new_text
        text = '\n'.join(body[:50000].splitlines()).replace('\xa0', ' ')
        reply = _QUOTE_BOUNDARY.split(text, maxsplit=1)[0]
        top, *inline = _QUOTE_LINE.split(reply, maxsplit=1)
        if _OPT_OUT_REQUEST.search(top) or (subject == original_subject and _OPT_OUT_REQUEST.search(subject)):
            return 'explicit'
        if ((inline and _OPT_OUT_REQUEST.search(inline[0].partition('\n')[2]))
                or (_OPT_OUT_REQUEST.search(original_subject) and subject != original_subject and not top.strip())):
            return 'review'
        return ''

    def sync(self, cancel=None):
        with self._lock, self._cancellable(cancel):
            account, password = self._account(require_connected=True)
            sent_warning = ''
            try:
                reconciliation = self.reconcile()
                if reconciliation and 'Не удалось проверить отправок:' in reconciliation:
                    sent_warning = reconciliation
            except SentReconciliationError as exc:
                sent_warning = f'{exc} Неясные отправки сохранены.'
            connection = None
            try:
                connection = self._imap(account, password)
                (matched, unsubscribed, possible), folder_warning = self._sync_reply_folders(connection, account)
                result = f'Новых ответов: {matched}' if matched else 'Почта обновлена'
                if unsubscribed:
                    result += f'. Отказов от писем: {unsubscribed}'
                if possible:
                    result += f'. Запросов на отписку для проверки: {possible}'
                warnings = [message for message in (sent_warning, folder_warning) if message]
                return '. '.join([result, *warnings])
            except (imaplib.IMAP4.error, OSError) as exc:
                self._check_cancelled()
                raise RuntimeError('Не удалось обновить почту. Проверьте соединение.') from exc
            finally:
                self._close_imap(connection)

    def _sync_reply_folders(self, connection, account):
        try:
            folders = self._folders(connection) if callable(getattr(connection, 'list', None)) else []
        except (imaplib.IMAP4.error, OSError):
            self._check_cancelled()
            folders = []
        options = self._reply_folder_options(folders, account)
        archives = {'all mail', 'all messages', 'archive', 'archives', 'архив', 'вся почта',
                    'tous les messages', 'alle nachrichten', 'archiv'}
        all_mail = next((folder for folder, _, name, flags in options if '\\all' in flags
                         or (account['provider'] == 'gmail' and name in ('all mail', 'вся почта'))), None)
        selected = {_mailbox_name(folder) for folder in self.get_reply_folders(account)}
        extra = [folder for folder, _, name, flags in options
                 if '\\archive' in flags or name in archives or _mailbox_name(folder) in selected]
        targets = ([all_mail] if all_mail else []) + ['INBOX'] + extra
        failures, completed = [], 0
        matched = unsubscribed = possible = 0
        for folder in dict.fromkeys(targets):
            self._check_cancelled()
            try:
                count, opt_outs, reviews = self._sync_reply_folder(connection, account, folder)
            except MailCancelled:
                raise
            except (RuntimeError, imaplib.IMAP4.error, OSError, ValueError) as exc:
                self._check_cancelled()
                log_exception('Синхронизация почтовой папки', exc)
                failures.append(exc)
                continue
            matched += count
            unsubscribed += opt_outs
            possible += reviews
            completed += 1
            if folder == all_mail:
                break
        if not completed:
            raise failures[0]
        warning = f'Проверены не все папки ответов. Папок с ошибками: {len(failures)}' if failures else ''
        return (matched, unsubscribed, possible), warning

    @staticmethod
    def _cursor_identity(account, folder):
        return normalize_email(account['email']), account['imap_host'].casefold(), account['imap_port'], _mailbox_name(folder)

    def _save_reply_cursor(self, account, folder, validity, uid):
        if folder == 'INBOX':
            self.store.execute("""UPDATE mail_accounts SET last_uid=?,uidvalidity=?,updated_at=? WHERE id=1
                AND email=? AND imap_host=? AND imap_port=?""",
                (uid, validity, now(), account['email'], account['imap_host'], account['imap_port']))
        else:
            self.store.execute("""INSERT INTO mail_folder_cursors(email,imap_host,imap_port,folder,uidvalidity,last_uid)
                VALUES(?,?,?,?,?,?) ON CONFLICT(email,imap_host,imap_port,folder) DO UPDATE SET
                uidvalidity=excluded.uidvalidity,last_uid=excluded.last_uid""",
                (*self._cursor_identity(account, folder), validity, uid))

    def _incoming_message_id(self, message, raw, account, folder, validity, uid):
        message_id = str(message.get('Message-ID', '')).strip()
        if message_id:
            return 'sha256:' + hashlib.sha256(message_id.encode()).hexdigest() if len(message_id) >= 500 else message_id
        mailbox = normalize_email(account['email']) + '@' + account['imap_host'].casefold()
        if folder == 'INBOX' and validity.isdecimal():
            legacy = 'imap:' + hashlib.sha256(f'{mailbox}:INBOX:{validity}:{uid}'.encode()).hexdigest()
            if self.store.one('''SELECT 1 FROM mail_messages WHERE message_id=?
                UNION ALL SELECT 1 FROM mail_opt_out_requests WHERE message_id=? LIMIT 1''', (legacy, legacy)):
                return legacy
        # A copy or move changes a mailbox UID. Identical messages still share
        # the same fingerprint when the server does not supply a Message-ID.
        return 'imap:' + hashlib.sha256(mailbox.encode() + b'\0' + raw).hexdigest()

    def _sync_reply_folder(self, connection, account, folder):
        cursor = account if folder == 'INBOX' else self.store.one(
            'SELECT uidvalidity,last_uid FROM mail_folder_cursors WHERE email=? AND imap_host=? AND imap_port=? AND folder=?',
            self._cursor_identity(account, folder)) or {}
        matched = unsubscribed = possible = 0
        status, _ = connection.select(_mailbox_argument(folder, connection), readonly=True)
        self._check_cancelled()
        if status != 'OK':
            raise RuntimeError('Папка входящих ответов недоступна.')
        validity_data = connection.response('UIDVALIDITY')[1] or [b'']
        validity = validity_data[0].decode('ascii', errors='ignore') if isinstance(validity_data[0], bytes) else str(validity_data[0])
        last_uid = int(cursor.get('last_uid') or 0)
        if validity != cursor.get('uidvalidity'):
            last_uid = 0
        elif last_uid and validity.isdecimal():
            # A cursor at or beyond the next UID cannot belong to this
            # mailbox state. Older builds could preserve an old cursor.
            next_data = connection.response('UIDNEXT')[1]
            next_value = next_data[0] if next_data else None
            if (isinstance(next_value, bytes) and re.fullmatch(rb'[1-9][0-9]{0,9}', next_value)
                    and int(next_value) <= min(last_uid, 2**32 - 1)):
                last_uid = 0
        if last_uid:
            criteria = ('UID', str(last_uid + 1) + ':*')
        else:
            # The first pass must also consider older unprocessed replies.
            # Subsequent passes advance the persisted UID in bounded batches.
            criteria = ('ALL',)
        state, result = connection.uid('search', None, *criteria)
        self._check_cancelled()
        if state != 'OK' or not result or (result[0] is not None and not isinstance(result[0], bytes)):
            raise RuntimeError('Не удалось получить новые письма.')
        uids = sorted({int(x) for x in (result[0] or b'').split() if x.isdigit() and int(x) > last_uid})[:100]
        for uid in uids:
            # Fetch size first, then a bounded body. Never set Seen.
            self._check_cancelled()
            state, size_data = connection.uid('fetch', str(uid), '(RFC822.SIZE)')
            self._check_cancelled()
            size_blob = b' '.join(item for item in size_data or [] if isinstance(item, bytes))
            sizes = re.findall(rb'RFC822.SIZE (\d+)', size_blob)
            if state != 'OK' or not sizes:
                raise RuntimeError('Не удалось прочитать письмо. Проверка продолжится с него при следующем обновлении.')
            large = int(sizes[0]) > MAX_MESSAGE_BYTES
            if large:
                state, data = connection.uid('fetch', str(uid), '(BODY.PEEK[HEADER]<0.262144>)')
            else:
                state, data = connection.uid('fetch', str(uid), '(BODY.PEEK[]<0.' + str(MAX_MESSAGE_BYTES) + '>)')
            self._check_cancelled()
            if state != 'OK':
                raise RuntimeError('Не удалось прочитать письмо. Проверка продолжится с него при следующем обновлении.')
            raw = next((item[1] for item in data or [] if isinstance(item, tuple)), None)
            if not isinstance(raw, bytes) or not raw:
                raise RuntimeError('Сервер не вернул содержимое письма. Повторите обновление почты.')
            if not large and len(raw) < int(sizes[0]):
                raise RuntimeError('Сервер вернул неполное письмо. Повторите обновление почты.')
            if large and b'\r\n\r\n' not in raw and b'\n\n' not in raw:
                raise RuntimeError('Не удалось прочитать полные заголовки большого письма. Повторите обновление почты.')
            if raw:
                message = email.message_from_bytes(raw, policy=policy.default)
                source = self._match_reply(message, account)
                message_id = self._incoming_message_id(message, raw, account, folder, validity, uid)
                unsubscribed += self._automatic_opt_out(message, account, message_id)
                matched_reply = source is not None
                auto = is_automatic(message, matched_reply=matched_reply)
                peer = normalize_email(parseaddr(str(message.get('From', '')))[1])
                body = 'Текст не загружен: письмо больше 2 МБ.' if large else message_text(message)
                request = self._opt_out_request(message, body if not large else '') if is_contact_email(peer) and not auto else ''
                review = bool(request and not self.store.one('SELECT email FROM opt_out WHERE normalize_email(email)=?', (peer,)))
                if source and review and request == 'explicit' and self.store.one("""SELECT 1 FROM mail_messages m
                        JOIN outbound_attempts a ON a.message_id=m.message_id
                        WHERE m.direction='outgoing' AND lower(m.sender)=? AND normalize_email(m.recipient)=?
                        AND m.product_id=? AND m.company_id=? AND a.status IN ('sent','uncertain') LIMIT 1""",
                        (account['email'].casefold(), peer, source['product_id'], source['company_id'])):
                    self._check_cancelled()
                    with self.store.db as db:
                        unsubscribed += self._record_opt_out(db, peer, 'Просьба об отписке в ответе', 'mail.opt_out_received')
                    review = False
                if not source and review and normalize_email(account['email']) in _recipient_addresses(message):
                    source = self.store.one("""SELECT product_id,company_id FROM mail_messages
                        WHERE direction='outgoing' AND lower(sender)=? AND normalize_email(recipient)=?
                        ORDER BY id DESC LIMIT 1""", (normalize_email(account['email']), peer))
                    if not source:
                        source = self.store.one("""SELECT f.product_id,f.company_id FROM company_fit f
                            JOIN company_contacts c ON c.company_id=f.company_id
                            WHERE c.kind='email' AND normalize_email(c.value)=? ORDER BY f.checked_at DESC LIMIT 1""", (peer,))
                external_parent = None
                if not source and not auto and is_contact_email(peer) and peer != account['email']:
                    external_parent = self._reply_parent(message, account, entire_chain=True)
                if source or external_parent:
                    try:
                        sent_at = parsedate_to_datetime(str(message.get('Date', ''))).astimezone(timezone.utc).isoformat()
                    except (TypeError, ValueError, OverflowError):
                        sent_at = now()
                    subject = str(message.get('Subject', ''))[:500]
                if source:
                    self._check_cancelled()
                    with self.store.db as db:
                        inserted = db.execute('INSERT OR IGNORE INTO mail_messages(product_id,company_id,message_id,in_reply_to,refs,direction,sender,recipient,subject,body,sent_at,is_reply,opt_out_review) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                            (source['product_id'], source['company_id'], message_id, str(message.get('In-Reply-To', '')),
                             str(message.get('References', '')), 'incoming', peer, account['email'],
                             subject, body, sent_at, int(matched_reply and not auto), int(review)))
                        if inserted.rowcount:
                            db.execute('DELETE FROM mail_reply_reviews WHERE message_id=?', (message_id,))
                    if inserted.rowcount:
                        matched += matched_reply and not auto
                        possible += review
                elif external_parent:
                    self._check_cancelled()
                    self.store.execute("""INSERT OR IGNORE INTO mail_reply_reviews(message_id,mailbox,imap_host,imap_port,
                        parent_id,product_id,company_id,sender,subject,sent_at) SELECT ?,?,?,?,?,?,?,?,?,?
                        WHERE NOT EXISTS (SELECT 1 FROM mail_messages WHERE message_id=?)""",
                        (message_id, *self._cursor_identity(account, folder)[:3], external_parent['message_id'],
                         external_parent['product_id'], external_parent['company_id'], peer, subject, sent_at, message_id))
            # Commit checkpoint only after successful processing.
            self._check_cancelled()
            self._save_reply_cursor(account, folder, validity, uid)
        if not uids:
            self._check_cancelled()
            self._save_reply_cursor(account, folder, validity, last_uid)
        return matched, unsubscribed, possible

    def disconnect(self):
        from sales_manager.storage.settings_save import apply_settings

        with self._lock:
            apply_settings(self.store, self.secrets, {}, {}, disconnect_mail=True)
            self._oauth_cache = None
            return 'Почта отключена'
