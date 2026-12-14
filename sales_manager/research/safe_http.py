"""Bounded public-page fetcher with DNS pinning and robots.txt checks.

Connections use a validated public IP, while TLS still validates the original
hostname. This avoids the DNS validation/connection rebinding race.
"""
import http.client
import codecs
import hashlib
import ipaddress
import json
import math
import re
import select
import socket
import ssl
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from sales_manager.core.diagnostics import log_transport

_PRODUCT_TOKEN = 'SalesManagerFirst'
USER_AGENT = f'{_PRODUCT_TOKEN}/1.0 (public business research; robots respected)'
_DNS_SLOTS = threading.BoundedSemaphore(4)
_HTTP_SLOTS = threading.BoundedSemaphore(6)
_ROBOTS_BACKOFF = 45
_ROBOTS_TTL = 86400
_ROBOTS_ORIGINS = 256
_MAX_CRAWL_DELAY = 60
# Only verified binary downloads from an official publisher get the same
# transfer budget as the public registers. HTML, CSV and robots keep theirs.
STATISTICS_BINARY_BYTES = 5_000_000
_STATISTICS_SIGNATURES = {
    b'%PDF-': ('application/pdf',),
    b'PK\x03\x04': ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     'application/vnd.ms-excel'),
    b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1': ('application/vnd.ms-excel',),
}
_XML_ENCODING = re.compile(br"""^<\?xml\s+[^?]*?\bencoding\s*=\s*(['"])([A-Za-z][\w.-]*)\1""")


def statistics_body_limit(prefix, content_type, limit, binary_limit):
    """Grant the larger budget only when the file signature and MIME agree."""
    mime = content_type.partition(';')[0].strip().lower()
    if any(prefix.startswith(signature) and (mime in types or mime == 'application/octet-stream')
           for signature, types in _STATISTICS_SIGNATURES.items()):
        return binary_limit
    return limit

class FetchError(RuntimeError):
    cache_ttl = 900


class TransientFetchError(FetchError):
    """A fetch failure that should not be cached."""

    cache_ttl = 0

    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


class DnsFetchError(TransientFetchError):
    """The resolver did not return an address for a public host."""


def _retry_after(value, default):
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return default
    return max(1, delay) if math.isfinite(delay) else default

def _robots_normalize(value):
    """Normalize URI octets, decoding only percent-encoded unreserved ASCII."""
    value = quote(value, safe="/%?:@!$&'()*+,;=-._~")
    def replace(match):
        octet = int(match.group(1), 16)
        char = chr(octet)
        return char if octet < 128 and (char.isalnum() or char in '-._~') else '%%%02X' % octet
    return re.sub(r'%([0-9a-fA-F]{2})', replace, value)


class RobotsRules:
    """RFC 9309 group selection and longest octet-pattern matching."""
    def __init__(self, lines):
        self.groups = []
        agents, rules, delays, saw_rule = [], [], [], False
        for line in lines:
            line = line.split('#', 1)[0].strip()
            if ':' not in line:
                continue
            name, value = (part.strip() for part in line.split(':', 1))
            name = name.casefold()
            if name == 'user-agent':
                if saw_rule:
                    self.groups.append((agents, rules, delays))
                    agents, rules, delays, saw_rule = [], [], [], False
                if value:
                    agents.append(value.casefold())
            elif agents and name in ('allow', 'disallow'):
                saw_rule = True
                if value:
                    rules.append((name == 'allow', value))
            elif agents and name == 'crawl-delay':
                try:
                    delay = float(value)
                    if math.isfinite(delay) and delay >= 0:
                        delays.append(delay)
                except ValueError:
                    pass
        if agents:
            self.groups.append((agents, rules, delays))

    def _selected(self, user_agent):
        product = user_agent.casefold().split('/', 1)[0]
        matched = [g for g in self.groups if product in g[0]]
        return matched or [g for g in self.groups if '*' in g[0]]

    def can_fetch(self, user_agent, url):
        parsed = urlsplit(url)
        path = parsed.path or '/'
        if path == '/robots.txt':
            return True
        if parsed.query:
            path += '?' + parsed.query
        path = _robots_normalize(path.replace('*', '%2A').replace('$', '%24'))
        best = (-1, True)
        for _, rules, _ in self._selected(user_agent):
            for allow, pattern in rules:
                anchored = pattern.endswith('$')
                if anchored:
                    pattern = pattern[:-1]
                parts = [_robots_normalize(part) for part in pattern.split('*')]
                expression = '^' + '.*'.join(re.escape(part) for part in parts) + ('$' if anchored else '')
                if re.search(expression, path):
                    # Percent escapes represent one octet, and '*'/'$' are not octets.
                    length = sum(len(re.sub(r'%[0-9A-F]{2}', 'X', part)) for part in parts)
                    best = max(best, (length, allow))
        return best[1]

    def crawl_delay(self, user_agent):
        delays = [delay for _, _, values in self._selected(user_agent) for delay in values]
        return max(delays, default=0)

def validate_url(url):
    if not isinstance(url, str) or len(url) > 2048 or re.search(r'[\x00-\x20\x7f\\]', url):
        raise FetchError('Некорректный адрес сайта.')
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').encode('idna').decode('ascii').lower().rstrip('.')
        port = parsed.port
    except (ValueError, UnicodeError) as exc:
        raise FetchError('Некорректный адрес сайта.') from exc
    if (parsed.scheme.lower() not in ('http', 'https') or not host or parsed.username is not None
            or '%' in host or re.search(r'[\x00-\x20\x7f\\/@?#]', host)):
        raise FetchError('Разрешены только публичные HTTP/HTTPS-сайты без логина в URL.')
    if host == 'localhost' or host.endswith(('.localhost', '.local', '.internal', '.home', '.lan')):
        raise FetchError('Локальные и внутренние адреса запрещены.')
    if port not in (None, 80, 443):
        raise FetchError('Разрешены только стандартные веб-порты 80 и 443.')
    netloc = ('[' + host + ']') if ':' in host else host
    if port:
        netloc += ':' + str(port)
    path = quote(parsed.path or '/', safe="/%:@!$&'()*+,;=-._~")
    query = quote(parsed.query, safe="%/?@:!$&'()*+,;=-._~")
    return urlunsplit((parsed.scheme.lower(), netloc, path, query, ''))


def _redirect_target(current, location, *, document):
    # http.client decodes the wire header as Latin-1. Some publishers send
    # UTF-8 filenames and literal spaces. Never repair the authority or controls.
    if re.search(r'[\x00-\x1f\x7f\\]', location):
        raise FetchError('Некорректный адрес перенаправления.')
    if document:
        try:
            location = location.encode('latin-1').decode('utf-8')
        except UnicodeError:
            pass
        location = location.replace(' ', '%20')
    try:
        return validate_url(urljoin(current, location))
    except ValueError as exc:
        raise FetchError('Некорректный адрес перенаправления.') from exc

def public_addresses(host, port):
    try:
        entries = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise DnsFetchError('Не удалось определить адрес сайта.') from exc
    addresses = list(dict.fromkeys(item[4][0] for item in entries))
    if not addresses:
        raise DnsFetchError('У сайта нет доступного адреса.')
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as exc:
            raise FetchError('Некорректный сетевой адрес.') from exc
        if not ip.is_global or ip.is_multicast or ip.is_unspecified:
            raise FetchError('Доступ к локальным, служебным и приватным сетям запрещён.')
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped and not ip.ipv4_mapped.is_global:
            raise FetchError('Приватный IPv4-адрес запрещён.')
    return addresses


def _bounded_call(slots, name, call, deadline, check_cancel, busy_error, timeout_error, *, before_start=None):
    # OS DNS and certificate checks can block independently of socket I/O.
    # Retain the slot until the call exits so repeated stops cannot accumulate threads.
    while True:
        check_cancel()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise busy_error
        if slots.acquire(timeout=min(.1, remaining)):
            break
    try:
        check_cancel()
        if before_start is not None:
            before_start()
    except BaseException:
        slots.release()
        raise
    finished = threading.Event()
    result = []

    def run():
        try:
            result.append(call())
        except BaseException as exc:
            result.append(exc)
        finally:
            slots.release()
            finished.set()

    try:
        threading.Thread(target=run, name=name, daemon=True).start()
    except RuntimeError:
        slots.release()
        raise busy_error from None
    while True:
        check_cancel()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise timeout_error
        if finished.wait(min(.1, remaining)):
            check_cancel()
            if time.monotonic() >= deadline:
                raise timeout_error
            if isinstance(result[0], BaseException):
                raise result[0]
            return result[0]


def _bounded_dns(host, port, deadline, check_cancel):
    return _bounded_call(
        _DNS_SLOTS, 'market-dns', lambda: public_addresses(host, port), deadline, check_cancel,
        TransientFetchError('Служба DNS занята; используем другие источники.'),
        TransientFetchError('Превышено время определения адреса DNS.'),
    )


class _PinnedRequest:
    def __init__(self, deadline):
        self.deadline = deadline
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._interrupt_socket = None

    def remaining(self, deadline=None):
        deadline = self.deadline if deadline is None else min(self.deadline, deadline)
        if self._stopped.is_set() or (remaining := deadline - time.monotonic()) <= 0:
            raise TransientFetchError('Превышено время загрузки.')
        return remaining

    def connect(self, destination, timeout, _source_address=None):
        address, _ = destination
        deadline = time.monotonic() + timeout
        self.remaining(deadline)
        raw = socket.socket(socket.AF_INET6 if ':' in address else socket.AF_INET)
        try:
            raw.setblocking(False)
            try:
                raw.connect(destination)
            except BlockingIOError:
                while True:
                    _, writable, failed = select.select([], [raw], [raw], min(.1, self.remaining(deadline)))
                    if writable or failed:
                        error = raw.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if error:
                            raise OSError(error, 'TCP connection failed')
                        break
            with self._lock:
                raw.settimeout(self.remaining(deadline))
                # TLS wrap detaches the original socket. A duplicate can still
                # wake the handshake or HTTP reader via shutdown().
                self._interrupt_socket = raw.dup()
            return raw
        except BaseException:
            raw.close()
            raise

    def release(self):
        with self._lock:
            if self._interrupt_socket is not None:
                self._interrupt_socket.close()
                self._interrupt_socket = None

    def stop(self):
        self._stopped.set()
        with self._lock:
            if self._interrupt_socket is not None:
                try:
                    self._interrupt_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, address, timeout):
        try:
            import truststore
            context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except ImportError:
            context = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=context)
        self.address = address

    def connect(self):
        raw = self._create_connection((self.address, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise

@dataclass
class FetchResult:
    url: str
    status: int
    content: bytes
    content_type: str = ''
    charset: str = ''
    retry_after: float = 0

    @property
    def media_type(self):
        # Match the actual MIME type, never a token inside its parameters.
        return self.content_type.partition(';')[0].strip().casefold()

    @property
    def text(self):
        encoding = self.charset
        if not encoding:
            if self.content.startswith(codecs.BOM_UTF8):
                encoding = 'utf-8-sig'
            elif self.content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
                encoding = 'utf-16'
            elif declaration := _XML_ENCODING.match(self.content[:1024]):
                encoding = declaration[2].decode('ascii')
            elif self.media_type in ('', 'text/html', 'application/xhtml+xml'):
                parser = _CharsetParser()
                parser.feed(self.content[:8192].decode('ascii', errors='ignore'))
                encoding = parser.charset
        try:
            return self.content.decode(encoding or 'utf-8', errors='replace')
        except (LookupError, UnicodeError, ValueError):
            return self.content.decode('utf-8', errors='replace')


class _CharsetParser(HTMLParser):
    """Read HTML declarations only; arbitrary body text cannot select a codec."""
    charset = ''

    def handle_starttag(self, tag, attrs):
        if tag != 'meta' or self.charset:
            return
        attrs = dict(attrs)
        value = attrs.get('charset') or ''
        if not value and (attrs.get('http-equiv') or '').casefold() == 'content-type':
            header = Message()
            header['Content-Type'] = attrs.get('content') or ''
            value = header.get_content_charset() or ''
        if value:
            try:
                codecs.lookup(value)
            except (LookupError, ValueError):
                return
            self.charset = value


class OriginPolicy:
    """Share robots, crawl intervals and server pauses, never cancellation tokens."""

    def __init__(self):
        self.robots = {}
        self.checked = {}
        self.retry_at = {}
        self.last_request = {}
        self.locks = OrderedDict()
        self.users = {}
        self.guard = threading.Lock()
        self.next_cleanup = 0


class SafeFetcher:
    def __init__(self, timeout=15, max_bytes=None, max_redirects=4, cancel_check=None, *, policy=None):
        self.timeout = timeout
        self.on_request = None
        self.market_policy = False
        self.max_bytes = 2_000_000 if max_bytes is None else max_bytes
        self._binary_limit = STATISTICS_BINARY_BYTES if max_bytes is None else min(max_bytes, STATISTICS_BINARY_BYTES)
        self.max_redirects = max_redirects
        self.cancel_check = cancel_check
        self._policy = policy or OriginPolicy()
        self._robots = self._policy.robots
        self._robots_checked_at = self._policy.checked
        self._robots_retry_at = self._policy.retry_at
        self._last_request = self._policy.last_request
        self._robots_locks = self._policy.locks
        self._robots_users = self._policy.users
        self._robots_registry_lock = self._policy.guard
        self._task = threading.local()

    def set_task_deadline(self, deadline):
        self._task.deadline = deadline

    @contextmanager
    def limit_task_time(self, seconds):
        previous = getattr(self._task, 'deadline', None)
        deadline = time.monotonic() + seconds
        self._task.deadline = min(previous, deadline) if previous is not None else deadline
        try:
            yield
        finally:
            self._task.deadline = previous

    def _check_cancel(self):
        if self.cancel_check is not None:
            self.cancel_check()
        deadline = getattr(self._task, 'deadline', None)
        if deadline is not None and time.monotonic() >= deadline:
            raise TransientFetchError('Исчерпано время проверки сайта.')

    def _wait(self, delay):
        if self.cancel_check is None:
            time.sleep(delay)
            return
        while delay > 0:
            self._check_cancel()
            step = min(.1, delay)
            time.sleep(step)
            delay -= step
        self._check_cancel()

    def _request(self, url, limit, timeout=None, truncate=False, *, binary_limit=None):
        """One request, with validated and pinned IP; no automatic redirects."""
        self._check_cancel()
        parsed = urlsplit(validate_url(url))
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        started = time.monotonic()
        request_id = hashlib.sha256(url.encode()).hexdigest()[:16]
        request = _PinnedRequest(deadline)
        try:
            addresses = _bounded_dns(parsed.hostname, port, deadline, self._check_cancel)
            result = _bounded_call(
                _HTTP_SLOTS, 'market-http',
                lambda: self._read_response(parsed, port, addresses, request, limit, truncate,
                                            binary_limit=binary_limit),
                deadline, self._check_cancel,
                TransientFetchError('Загрузка сайтов временно занята; повторите позже.'),
                TransientFetchError('Превышено время загрузки.'),
            )
        except RuntimeError as exc:
            log_transport('public_web', 'GET', started, error=exc, request_id=request_id, host=parsed.hostname)
            raise
        finally:
            request.stop()
        log_transport('public_web', 'GET', started, status=result[0], bytes_count=len(result[2]),
                      request_id=request_id, host=parsed.hostname)
        return result

    def _read_response(self, parsed, port, addresses, request, limit, truncate, *, binary_limit=None):
        error = None
        candidates = addresses[:3]
        for index, address in enumerate(candidates):
            budget = request.remaining() / (len(candidates) - index)
            deadline = time.monotonic() + budget
            try:
                with ExitStack() as cleanup:
                    cleanup.callback(request.release)
                    remaining = request.remaining(deadline)
                    if parsed.scheme == 'https':
                        conn = _PinnedHTTPS(parsed.hostname, port, address, remaining)
                    else:
                        conn = http.client.HTTPConnection(address, port, timeout=remaining)
                    cleanup.callback(conn.close)
                    conn._create_connection = request.connect
                    if self.on_request:
                        self.on_request(parsed.geturl())
                    conn.timeout = request.remaining(deadline)
                    conn.request('GET', urlunsplit(('', '', parsed.path or '/', parsed.query, '')),
                                 headers={'Host': parsed.netloc, 'User-Agent': USER_AGENT,
                                          'Accept': ('text/html,text/plain,application/xhtml+xml,'
                                                     'application/xml,text/xml,application/rss+xml,application/atom+xml'),
                                          'Accept-Encoding': 'identity', 'Connection': 'close'})
                    connected = conn.sock
                    if connected is not None:
                        connected.settimeout(request.remaining(deadline))
                    response = conn.getresponse()
                    cleanup.callback(response.close)
                    headers = {k.lower(): v for k, v in response.getheaders()}
                    if response.status in (301, 302, 303, 307, 308):
                        return response.status, headers, b''
                    length = headers.get('content-length', '')
                    if length and (not re.fullmatch('[0-9]{1,18}', length)):
                        raise FetchError('Некорректная длина ответа сайта.')
                    declared_size = int(length) if length else None
                    ceiling = binary_limit if binary_limit and response.status == 200 else limit
                    if not truncate and declared_size is not None and declared_size > ceiling:
                        raise FetchError('Страница превышает допустимый размер.')
                    if connected is not None and connected.fileno() >= 0:
                        connected.settimeout(request.remaining())
                    chunks, total = [], 0
                    body_limit = limit
                    if ceiling > limit:
                        prefix = response.read(8)
                        chunks.append(prefix)
                        total = len(prefix)
                        body_limit = statistics_body_limit(prefix, headers.get('content-type', ''), limit, ceiling)
                        if declared_size is not None and declared_size > body_limit:
                            raise FetchError('Страница превышает допустимый размер.')
                    while True:
                        request.remaining()
                        chunk = response.read(min(65536, body_limit + 1 - total))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                        if total > limit and truncate:
                            return response.status, headers, b''.join(chunks)[:limit]
                        if total > body_limit:
                            raise FetchError('Превышен лимит размера загрузки.')
                    if declared_size is not None and total != declared_size and response.status == 200:
                        raise TransientFetchError('Загрузка документа прервана.')
                    return response.status, headers, b''.join(chunks)
            except (OSError, http.client.HTTPException, TransientFetchError) as exc:
                error = exc
        failure = (TransientFetchError if not isinstance(error, ssl.SSLCertVerificationError)
                   else FetchError)
        if isinstance(error, (TimeoutError, TransientFetchError)):
            raise TransientFetchError('Превышено время загрузки.') from error
        raise failure('Сайт недоступен или не прошёл проверку TLS.') from error

    def _raw(self, url, limit, respect_robots=False, truncate=False, *, statistical_document=False,
             redirect_allowed=None):
        current = validate_url(url)
        task_deadline = getattr(self._task, 'deadline', None)
        catalog = redirect_allowed is not None
        binary_link = catalog and re.search(r'(?:\.(?:xlsx?|pdf)$|/(?:download|file)/)', urlsplit(current).path, re.I)
        deadline = time.monotonic() + (min(45, 3 * self.timeout) if binary_link else self.timeout)
        if task_deadline is not None:
            deadline = min(deadline, task_deadline)
        max_redirects = max(5, self.max_redirects) if truncate else self.max_redirects
        for hop in range(max_redirects + 1):
            self._check_cancel()
            policy_started = time.monotonic()
            if policy_started >= deadline:
                raise TransientFetchError('Превышено время загрузки.')
            if respect_robots:
                self._check_robots(current)
                # Site policy can require a longer wait than the network timeout.
                deadline += time.monotonic() - policy_started
                if task_deadline is not None:
                    deadline = min(deadline, task_deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransientFetchError('Превышено время загрузки.')
            if truncate:
                status, headers, content = self._request(current, limit, timeout=remaining, truncate=True)
            elif catalog:
                status, headers, content = self._request(current, limit, timeout=remaining,
                                                         binary_limit=self._binary_limit)
            else:
                status, headers, content = self._request(current, limit, timeout=remaining)
            if status in (301, 302, 303, 307, 308):
                location = headers.get('location')
                if not location or hop == max_redirects:
                    raise FetchError('Слишком много перенаправлений сайта.')
                target = _redirect_target(current, location, document=statistical_document or catalog)
                if redirect_allowed and not redirect_allowed(target):
                    raise FetchError('Перенаправление за пределы сайта издателя статистики.')
                if statistical_document and (urlsplit(target).scheme, urlsplit(target).hostname) != (
                        'https', urlsplit(current).hostname):
                    raise FetchError('Статистическая таблица перенаправлена на другой сайт.')
                current = target
                continue
            ctype = headers.get('content-type', '')
            header = Message()
            header['Content-Type'] = ctype
            charset = header.get_content_charset() or ''
            retry = (_retry_after(headers.get('retry-after'), 60)
                     if status == 429 or (status >= 500 and headers.get('retry-after')) else 0)
            return FetchResult(current, status, content, ctype, charset, retry)
        raise FetchError('Не удалось загрузить страницу.')

    def _check_robots(self, url):
        parsed = urlsplit(url)
        default_port = 443 if parsed.scheme == 'https' else 80
        origin = f'{parsed.scheme}://{parsed.netloc.removesuffix(f":{default_port}")}'
        # Independent hosts may redirect to one origin during a parallel batch.
        # Reserve its next permitted request atomically, including robots load.
        self._check_cancel()
        with self._robots_registry_lock:
            lock = self._robots_locks.get(origin)
            if lock is None:
                lock = self._robots_locks[origin] = threading.RLock()
            self._robots_locks.move_to_end(origin)
            self._robots_users[origin] = self._robots_users.get(origin, 0) + 1
            self._prune_robots_locked(time.monotonic())
        try:
            while not lock.acquire(timeout=.1):
                self._check_cancel()
            try:
                self._check_cancel()
                self._check_robots_locked(url, origin)
            finally:
                lock.release()
        finally:
            with self._robots_registry_lock:
                self._robots_users[origin] -= 1
                if not self._robots_users[origin]:
                    del self._robots_users[origin]

    def _prune_robots_locked(self, timestamp):
        if (timestamp < self._policy.next_cleanup
                and len(self._robots_locks) <= _ROBOTS_ORIGINS):
            return
        self._policy.next_cleanup = timestamp + _MAX_CRAWL_DELAY
        for origin in list(self._robots_locks):
            if origin in self._robots_users:
                continue
            last_request = self._last_request.get(origin)
            if (timestamp < self._robots_retry_at.get(origin, 0)
                    or (last_request is not None and timestamp < last_request + _MAX_CRAWL_DELAY)):
                continue
            checked_at = self._robots_checked_at.get(origin)
            if (len(self._robots_locks) > _ROBOTS_ORIGINS
                    or checked_at is None or timestamp >= checked_at + _ROBOTS_TTL):
                self._robots_locks.pop(origin, None)
                self._robots.pop(origin, None)
                self._robots_checked_at.pop(origin, None)
                self._robots_retry_at.pop(origin, None)
                self._last_request.pop(origin, None)

    def _check_robots_locked(self, url, origin):
        timestamp = time.monotonic()
        if timestamp < self._robots_retry_at.get(origin, 0):
            message = ('Сайт временно недоступен. Повторный запрос отложен.'
                       if origin in self._robots else 'robots.txt временно недоступен.')
            raise TransientFetchError(message, self._robots_retry_at[origin] - timestamp)
        self._robots_retry_at.pop(origin, None)
        if origin not in self._robots or timestamp - self._robots_checked_at.get(origin, 0) >= _ROBOTS_TTL:
            result = self._raw(origin + '/robots.txt', 500 * 1024, truncate=True)
            if result.status in (408, 425, 429) or 500 <= result.status < 600:
                delay = max(_ROBOTS_BACKOFF, result.retry_after)
                self._robots_retry_at[origin] = time.monotonic() + delay
                raise TransientFetchError('robots.txt временно недоступен.', delay)
            if result.status in (401, 403):
                raise FetchError('Сайт ограничил доступ к robots.txt.')
            robot = RobotsRules(result.text.splitlines() if result.status == 200 else [])
            self._robots[origin] = robot
            self._robots_checked_at[origin] = time.monotonic()
        robot = self._robots[origin]
        if not robot.can_fetch(_PRODUCT_TOKEN, url):
            raise FetchError('Сайт запретил автоматическое чтение этого раздела (robots.txt).')
        delay = max(.35, robot.crawl_delay(_PRODUCT_TOKEN))
        if delay > _MAX_CRAWL_DELAY:
            raise FetchError('Сайт требует длительную паузу robots.txt; автоматический обход остановлен.')
        last_request = self._last_request.get(origin)
        if last_request is not None:
            remaining = delay - (time.monotonic() - last_request)
            if remaining > 0:
                self._wait(remaining)
        self._last_request[origin] = time.monotonic()

    def fetch(self, url):
        result = self._raw(url, self.max_bytes, respect_robots=True)
        if result.status != 200:
            self._status_error(result, 'Сайт', 'данные не получены')
        if result.media_type and result.media_type not in ('text/html', 'text/plain', 'application/xhtml+xml'):
            raise FetchError('Этот тип документа не поддерживается; ожидается HTML или текст.')
        return result

    def fetch_document(self, url):
        """RSS/sitemap XML follows the same public-IP, robots and size policy."""
        result = self._raw(url, self.max_bytes, respect_robots=True)
        if result.status != 200:
            self._status_error(result, 'Источник', 'документ не получен')
        if result.media_type and not (result.media_type in (
                'application/xml', 'text/xml', 'text/plain', 'text/html', 'application/rss', 'application/atom')
                or result.media_type.endswith('+xml')):
            raise FetchError('Ожидается XML/RSS или публичная текстовая страница.')
        return result

    def fetch_spreadsheet(self, url, *, max_bytes=None):
        limit = self.max_bytes if max_bytes is None else max_bytes
        result = self._raw(url, limit, respect_robots=True, statistical_document=True)
        if result.status != 200:
            self._status_error(result, 'Источник статистики', 'таблица не получена')
        if result.media_type not in ('application/vnd.ms-excel',
                                     'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                     'application/octet-stream'):
            raise FetchError('Ожидается публичная таблица Excel.')
        return result

    def fetch_statistics_resource(self, url, portal_url):
        """A catalog can link to an extensionless download or an HTML landing page."""
        from .public_sources import statistics_publisher_url

        if not statistics_publisher_url(url, portal_url):
            raise FetchError('Адрес статистического документа вне сайта издателя.')
        result = self._raw(url, min(self.max_bytes, self._binary_limit), respect_robots=True,
                           redirect_allowed=lambda target: statistics_publisher_url(target, portal_url))
        if result.status != 200:
            self._status_error(result, 'Источник статистики', 'документ не получен')
        return result

    def fetch_public_json(self, url):
        result = self._raw(url, self.max_bytes, respect_robots=True, statistical_document=True)
        if result.status != 200:
            self._status_error(result, 'Источник статистики', 'данные не получены')
        if result.media_type not in ('application/json', 'text/json'):
            raise FetchError('Ожидается опубликованный документ JSON.')
        try:
            return json.loads(result.content)
        except (UnicodeError, ValueError) as exc:
            raise FetchError('Источник вернул некорректный JSON.') from exc

    def fetch_statistics_pdf(self, url):
        result = self._raw(url, self.max_bytes, respect_robots=True, statistical_document=True)
        if result.status != 200:
            self._status_error(result, 'Источник статистики', 'отчёт не получен')
        if (result.media_type not in ('application/pdf', 'application/octet-stream')
                or not result.content.startswith(b'%PDF-')):
            raise FetchError('Ожидается опубликованный PDF-отчёт.')
        return result

    def _status_error(self, result, label, ending):
        message = f'{label} ответил HTTP {result.status}; {ending}.'
        if result.status == 429 or (result.status >= 500 and result.retry_after):
            parsed = urlsplit(result.url)
            origin = f'{parsed.scheme}://{parsed.netloc.removesuffix(":443" if parsed.scheme == "https" else ":80")}'
            with self._robots_registry_lock:
                self._robots_retry_at[origin] = max(self._robots_retry_at.get(origin, 0),
                                                    time.monotonic() + (result.retry_after or 60))
            raise TransientFetchError(message, result.retry_after or 60)
        if result.status in (408, 425) or result.status >= 500:
            raise TransientFetchError(message)
        error = FetchError(message)
        if result.status in (404, 410):
            error.cache_ttl = 1800
        raise error
