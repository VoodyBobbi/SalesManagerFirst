import socketserver
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from sales_manager.research import safe_http
from sales_manager.research.service import Paused, ResearchService
from sales_manager.storage import Store
from sales_manager.ui import app


@pytest.fixture
def stall_server(monkeypatch):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            if self.server.stage == 'tls':
                self.request.recv(65536)
            else:
                path = self.rfile.readline().split()[1]
                while self.rfile.readline() not in (b'\r\n', b''):
                    pass
                self.server.paths.append(path)
                if path == b'/robots.txt':
                    self.respond(b'User-agent: *\nAllow: /\n')
                    return
                if self.server.respond_now.is_set():
                    self.respond('ООО Локальный завод. Мы производим мебель.'.encode())
                    return
                if self.server.stage == 'body':
                    self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 300\r\nConnection: close\r\n\r\nA')
                if self.server.stage == 'drip':
                    self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 300\r\nConnection: close\r\n\r\n')
                    try:
                        for _ in range(30):
                            self.wfile.write(b'A')
                            time.sleep(.035)
                    except OSError:
                        self.server.disconnected.set()
                    return
            self.server.stalled.set()
            try:
                while self.request.recv(65536):
                    pass
            except ConnectionResetError:
                pass
            self.server.disconnected.set()

        def respond(self, body):
            self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n'
                             b'Connection: close\r\nContent-Length: %d\r\n\r\n' % len(body) + body)

    with socketserver.ThreadingTCPServer(('127.0.0.1', 0), Handler) as server:
        server.daemon_threads = True
        server.stage = 'headers'
        server.stalled = threading.Event()
        server.disconnected = threading.Event()
        server.respond_now = threading.Event()
        server.paths = []
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
        thread.start()
        connect = safe_http._PinnedRequest.connect

        def connect_local(request, destination, timeout, source_address=None):
            assert destination == ('93.184.215.14', 443 if server.stage == 'tls' else 80)
            return connect(request, server.server_address, timeout, source_address)

        monkeypatch.setattr(safe_http, 'public_addresses', lambda *args: ['93.184.215.14'])
        monkeypatch.setattr(safe_http._PinnedRequest, 'connect', connect_local)
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=1)


def test_slow_first_address_leaves_time_for_another_public_address(stall_server, monkeypatch):
    stall_server.respond_now.set()
    connect = safe_http._PinnedRequest.connect
    attempted = []

    def fallback(request, destination, timeout, source_address=None):
        attempted.append(destination[0])
        if destination[0] == '93.184.215.13':
            time.sleep(timeout)
            raise TimeoutError()
        return connect(request, destination, timeout, source_address)

    monkeypatch.setattr(safe_http, 'public_addresses', lambda *_: ['93.184.215.13', '93.184.215.14'])
    monkeypatch.setattr(safe_http._PinnedRequest, 'connect', fallback)
    status, _, content = safe_http.SafeFetcher(timeout=.8)._request('http://buyer.example/', 1024)
    assert status == 200 and content
    assert attempted == ['93.184.215.13', '93.184.215.14']


@pytest.mark.parametrize('stage', ['tls', 'headers', 'body'])
def test_cancel_interrupts_in_flight_socket(stall_server, stage):
    stall_server.stage = stage
    cancelled = threading.Event()

    def check():
        if cancelled.is_set():
            raise Paused('cancelled')

    scheme = 'https' if stage == 'tls' else 'http'
    fetcher = safe_http.SafeFetcher(timeout=5, cancel_check=check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(fetcher._request, f'{scheme}://buyer.example/', 1024)
        assert stall_server.stalled.wait(2)
        cancelled.set()
        with pytest.raises(Paused):
            result.result(timeout=1)
        assert stall_server.disconnected.wait(1)


def test_cancel_releases_socket_during_tcp_connect(monkeypatch):
    connecting = threading.Event()
    closed = threading.Event()
    cancelled = threading.Event()

    class ConnectingSocket:
        def __init__(self, _family):
            pass

        def setblocking(self, _enabled):
            pass

        def connect(self, _destination):
            connecting.set()
            raise BlockingIOError

        def close(self):
            closed.set()

    def select(_read, _write, _failed, timeout):
        time.sleep(timeout)
        return [], [], []

    def check():
        if cancelled.is_set():
            raise Paused('cancelled')

    monkeypatch.setattr(safe_http, 'public_addresses', lambda *args: ['93.184.215.14'])
    monkeypatch.setattr(safe_http.socket, 'socket', ConnectingSocket)
    monkeypatch.setattr(safe_http.select, 'select', select)
    fetcher = safe_http.SafeFetcher(timeout=5, cancel_check=check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(fetcher._request, 'http://buyer.example/', 1024)
        assert connecting.wait(2)
        cancelled.set()
        with pytest.raises(Paused):
            result.result(timeout=1)
        assert closed.wait(1)


def test_slow_stream_cannot_extend_request_deadline(stall_server):
    stall_server.stage = 'drip'
    fetcher = safe_http.SafeFetcher(timeout=.3)
    start = time.monotonic()
    with pytest.raises(safe_http.FetchError, match='Превышено время загрузки'):
        fetcher._request('http://buyer.example/', 1024)
    assert time.monotonic() - start < .8
    assert stall_server.disconnected.wait(1)


class EmptySecrets:
    def get(self, _key, default=''):
        return default


def test_close_during_http_headers_keeps_queue_resumable(qtbot, tmp_path, monkeypatch, stall_server):
    path = tmp_path / 'interrupted.sqlite3'
    store = Store(path)
    store.set_setting('search.page_limit', 1)
    secrets = EmptySecrets()
    view = app.Window(store=store, secrets=secrets)
    qtbot.addWidget(view)
    view.show()
    view.timer.stop()
    view.startup_mail_timer.stop()
    view.recovery_timer.stop()
    monkeypatch.setattr(view.research, '_providers', dict)
    qtbot.waitUntil(lambda: not view.workers, timeout=5000)
    countries = ['Россия']
    pid = store.ensure_product('картонная коробка')['id']
    view.countries = countries
    view.product_id = pid
    view.start_research('companies', manual_url='http://buyer.example/')
    qtbot.waitUntil(stall_server.stalled.is_set, timeout=2000)
    view.close()
    qtbot.waitUntil(lambda: not view.isVisible(), timeout=1000)
    assert not view.workers
    assert stall_server.disconnected.wait(1)
    assert sorted(item.name for item in tmp_path.glob('interrupted.sqlite3*')) == [path.name]

    resumed_store = Store(path)
    try:
        run = resumed_store.one('SELECT id,status,reason FROM job_runs')
        assert (run['status'], run['reason']) == ('interrupted', 'interrupted')
        job = resumed_store.one('SELECT status,error FROM job_queue')
        assert (job['status'], job['error']) == ('pending', '')
        assert resumed_store.one('SELECT id FROM sources') is None

        stall_server.respond_now.set()
        restarted = ResearchService(resumed_store, secrets)
        monkeypatch.setattr(restarted, '_providers', dict)
        restarted.resume_companies(run['id'], pid, countries)
        assert resumed_store.one('SELECT status FROM job_queue')['status'] == 'done'
        assert resumed_store.one("SELECT url FROM sources WHERE url='http://buyer.example/'")
        assert stall_server.paths == [b'/robots.txt', b'/', b'/robots.txt', b'/']
    finally:
        resumed_store.close()


def test_cancelled_tavily_transport_does_not_keep_sqlite_open(tmp_path, monkeypatch):
    from sales_manager.research import service as module

    path = tmp_path / 'shutdown.sqlite3'
    store = Store(path)
    store.set_setting('search.tavily_generation', 'test')
    service = ResearchService(store, EmptySecrets())
    service._company_scope = 'test'
    service._cancel = threading.Event()
    entered, release, finished = (threading.Event() for _ in range(3))

    def blocked_http(*args, **kwargs):
        entered.set()
        release.wait(5)
        finished.set()

    def request():
        try:
            service._provider_request('POST', 'https://api.tavily.com/search', tavily_binding=('', 'test'))
        finally:
            store.close()

    monkeypatch.setattr(module, 'json_http', blocked_http)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(request)
        try:
            assert entered.wait(2)
            service._cancel.set()
            with pytest.raises(Paused):
                future.result(timeout=2)
            store.close()
            assert not finished.is_set()
            assert sorted(item.name for item in tmp_path.glob('shutdown.sqlite3*')) == [path.name]
        finally:
            store.close()
            release.set()
            assert finished.wait(2)
