"""Opt-in real market check, isolated from user data, accounts and credentials."""
import argparse
import hashlib
import json
import sys
import threading
import time
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sales_manager.research import ResearchService
from sales_manager.research.market import market_evidence
from sales_manager.research.providers import ANONYMOUS_KEYED_PROVIDERS, KEYED_PROVIDERS, KEYLESS_PROVIDERS, ProviderError, RSSProvider
from sales_manager.research.safe_http import (FetchError, FetchResult, TransientFetchError,
                                               statistics_body_limit, validate_url)
from sales_manager.storage import Store


class EmptySecrets:
    def get(self, key, default=''):
        return default


class FeedOnlyResearch(ResearchService):
    def _providers(self, **kwargs):
        providers = super()._providers(**kwargs)
        if feed := providers.get('rss'):
            feed._use_regional_discovery = False
        return providers

    def _discover_published_feeds(self, run_id, metadata):
        # A paired comparison uses the same configured feed list on each run.
        return


class SnapshotError(FetchError):
    """The recording cannot supply a valid response for this request."""


class DocumentArchive:
    """Capture bounded, resolved documents at the boundary shared by all public readers."""

    def __init__(self, snapshots, replay_root, recorded):
        self.snapshots = snapshots
        self.replay_root = replay_root
        self.recorded = {}
        for item in recorded:
            self.recorded.setdefault(item['url'], []).append(item)
        self.requests = []
        self.lock = threading.Lock()
        self.network_attempts = 0

    def install(self, service):
        original_raw = service.fetcher._raw
        original_attempt = service._market_http_attempt

        def count_http_attempt(identity):
            with self.lock:
                self.network_attempts += 1
            original_attempt(identity)

        service.fetcher.on_request = service._market_http_attempt = count_http_attempt
        if self.replay_root:
            def unavailable_provider(method, url, **kwargs):
                with self.lock:
                    self.requests.append({'url': url, 'missing': True})
                raise ProviderError('В записи документов нет ответа API: ' + url)
            service._provider_request = unavailable_provider

        def read_document(url, limit, respect_robots=False, truncate=False, **kwargs):
            # The live raw reader enforces DNS, robots, redirects and TLS.
            # Its internal robots reads are already part of that transaction.
            if not respect_robots and not self.replay_root:
                return original_raw(url, limit, respect_robots, truncate, **kwargs)
            request = {'url': url, 'started_at': datetime.now(timezone.utc).isoformat()}
            started = time.monotonic()
            with self.lock:
                self.requests.append(request)
                entries = self.recorded.get(url)
                entry = entries.pop(0) if entries else None
            try:
                if self.replay_root:
                    if not entry or entry.get('missing'):
                        raise SnapshotError('Нет сохранённого ответа: ' + url)
                    result = self._replay(entry, url, limit, binary_limit=service.fetcher._binary_limit, **kwargs)
                    request['replayed'] = True
                else:
                    result = original_raw(url, limit, respect_robots, truncate, **kwargs)
                name = hashlib.sha256(result.content).hexdigest() + '.bin'
                (self.snapshots / name).write_bytes(result.content)
                request.update(status=result.status, resolved_url=result.url,
                               content_type=result.content_type, charset=result.charset,
                               retry_after=result.retry_after, bytes=len(result.content), snapshot=name)
                return result
            except Exception as exc:
                if isinstance(exc, SnapshotError):
                    request['missing'] = True
                request.update(error=type(exc).__name__ + ': ' + str(exc),
                               retry_after=getattr(exc, 'retry_after', 0))
                raise
            finally:
                request['seconds'] = round(time.monotonic() - started, 3)

        service.fetcher._raw = read_document

    def _replay(self, entry, url, limit, *, statistical_document=False, redirect_allowed=None, binary_limit=None):
        if 'error' in entry:
            name, _, message = entry['error'].partition(': ')
            if name in ('TransientFetchError', 'DnsFetchError'):
                raise TransientFetchError(message, entry.get('retry_after', 0))
            raise FetchError(message or entry['error'])
        base = (self.replay_root / 'responses').resolve()
        try:
            path = (base / entry['snapshot']).resolve()
            ceiling = binary_limit if redirect_allowed and binary_limit and entry.get('status') == 200 else limit
            if path.parent != base or path.stat().st_size > ceiling:
                raise SnapshotError('Некорректный путь или размер сохранённого ответа.')
            with path.open('rb') as stream:
                prefix = stream.read(8)
                allowed = statistics_body_limit(prefix, entry.get('content_type', ''), limit, ceiling)
                body = prefix + stream.read(max(0, allowed + 1 - len(prefix)))
            if len(body) > allowed:
                raise SnapshotError('Сохранённый ответ превышает лимит своего формата.')
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise SnapshotError('Не удалось прочитать сохранённый ответ: ' + url) from exc
        if (len(body) != entry.get('bytes', len(body)) or
                (path.suffix == '.bin' and path.stem != hashlib.sha256(body).hexdigest())):
            raise SnapshotError('Содержимое сохранённого ответа изменилось: ' + url)
        resolved = validate_url(entry.get('resolved_url') or url)
        if redirect_allowed and not redirect_allowed(resolved):
            raise FetchError('Сохранённый документ вне сайта издателя.')
        if statistical_document and resolved != url and (
                urlsplit(resolved).scheme != 'https' or urlsplit(resolved).hostname != urlsplit(url).hostname):
            raise FetchError('Сохранённая таблица перенаправлена на другой сайт.')
        header = Message()
        header['Content-Type'] = entry.get('content_type', '')
        return FetchResult(resolved, entry['status'], body, header['Content-Type'],
                           entry.get('charset') or header.get_content_charset() or '',
                           entry.get('retry_after', 0))


def check(directory, request_limit=90, timeout=1200, replay_from=None, countries=None, feeds_only=False):
    from sales_manager.core.diagnostics import configure_diagnostics
    replay_root = Path(replay_from).resolve() if replay_from else None
    replay_report = json.loads((replay_root / 'result.json').read_text(encoding='utf-8')) if replay_root else {}
    countries = countries or replay_report.get('countries') or ['Россия']
    feeds_only = feeds_only or replay_report.get('feeds_only', False)
    destination = Path(directory).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    if (destination / 'research.sqlite3').exists():
        raise ValueError('Для независимой проверки укажите новый каталог без предыдущей базы.')
    snapshots = destination / 'responses'
    snapshots.mkdir(exist_ok=True)
    configure_diagnostics(destination)
    store = Store(destination / 'research.sqlite3')
    # Replay captures only fetched documents; do not make JSON API requests
    # during replay. Live runs exercise all available open market adapters.
    from sales_manager.research.registry import market_source_names
    providers = {'rss'} if replay_from or feeds_only else (
        set(market_source_names()) & (set(KEYLESS_PROVIDERS) | ANONYMOUS_KEYED_PROVIDERS))
    for name in {*KEYED_PROVIDERS, *KEYLESS_PROVIDERS}:
        store.set_setting('search.' + name + '_enabled', name in providers)
    store.set_setting('search.rss_urls', RSSProvider.DEFAULT_URLS)
    store.set_setting('search.free_confirmed', False)
    store.set_setting('search.request_limit', request_limit)
    service_type = FeedOnlyResearch if feeds_only else ResearchService
    service = service_type(store, EmptySecrets())
    archive = DocumentArchive(snapshots, replay_root, replay_report.get('transport', []))
    archive.install(service)
    progress = []
    before_usage = store.one('SELECT COUNT(*) n FROM usage_log')['n']

    cancel = threading.Event()
    timer = threading.Timer(timeout, cancel.set)
    started = time.monotonic()
    cpu_started = time.process_time()
    timer.start()
    result = {}

    def emit(message):
        progress.append(str(message))

    try:
        result = service.research_market(countries, emit, cancel)
        while result['status'] == 'paused' and not cancel.is_set():
            row = store.one("""SELECT MIN(COALESCE(json_extract(payload,'$.ready_at'),0)) ready
                FROM job_queue WHERE run_id=? AND status IN ('pending','deferred')""", (result['run_id'],))
            if cancel.wait(max(0.1, (row['ready'] or 0) - time.time())):
                break
            result = service.resume_market(result['run_id'], countries, emit, cancel)
    except Exception as exc:
        result = {'status': 'error', 'error': type(exc).__name__ + ': ' + str(exc)}
        emit(result['error'])
    finally:
        timer.cancel()
        ranking = result.pop('ranking', None) or service.market_ranking(countries)
        result.update(
            checked_at=datetime.now(timezone.utc).isoformat(),
            seconds=round(time.monotonic() - started, 3),
            cpu_seconds=round(time.process_time() - cpu_started, 3),
            countries=countries, providers=sorted(providers), feed_urls=RSSProvider.DEFAULT_URLS,
            mode='reprocessed_saved_responses' if replay_root else 'live_network',
            replay_source=str(replay_root) if replay_root else None,
            feeds_only=feeds_only, network_attempts=archive.network_attempts,
            replay_missing=sum(bool(item.get('missing')) for item in archive.requests),
            request_limit=request_limit, diagnostic_timeout=timeout,
            new_usage_records=store.one('SELECT COUNT(*) n FROM usage_log')['n'] - before_usage,
            ai_usage=store.one("SELECT COUNT(*) n FROM usage_log WHERE provider='gigachat'")['n'],
            ranking=ranking,
            facts={row['name']: [{key: source.get(key) for key in
                                  ('url', 'title', 'published_at', 'excerpt', 'fact')}
                                 for source in market_evidence(store, row['id'], countries)]
                   for row in ranking['rows']},
            observations=store.query('SELECT product_id,metric,value,unit,period,country,published_at,excerpt FROM market_observations'),
            queue=store.query('SELECT status,COUNT(*) n FROM job_queue GROUP BY status'),
            transport=archive.requests, progress=progress,
        )
        selected = set(service._countries(countries))
        rows = ranking.get('rows', [])
        represented = {market['country'] for row in rows for market in row.get('index_inputs', ())
                       if market.get('index') is not None}
        result['countries_with_ranked_evidence'] = sorted(represented)
        result['positive_control_passed'] = bool(
            result.get('status') == 'complete' and rows and not cancel.is_set()
            and not any(item['status'] in ('pending', 'running', 'deferred') for item in result['queue'])
            and all(type(row.get('demand_percent')) in (int, float)
                    and 0 <= row['demand_percent'] <= 100
                    and row.get('index_inputs')
                    and all(market.get('country') in selected for market in row['index_inputs'])
                    and result['facts'].get(row['name']) for row in rows)
            and result['ai_usage'] == 0
            and (not replay_root or (result['network_attempts'] == 0 and result['replay_missing'] == 0))
            and (replay_root or feeds_only or len(result.get('live_sources', ())) >= 2)
            and (len(selected) == 1 or len(represented) >= 2))
        (destination / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({key: result[key] for key in ('status', 'seconds', 'new_usage_records', 'ai_usage')}, ensure_ascii=False), flush=True)
        print(json.dumps([{'name': row['name'], 'basis': row['basis'], 'sources': row['count']}
                          for row in ranking['rows']], ensure_ascii=False, indent=2), flush=True)
        print('Report: ' + str(destination / 'result.json'), flush=True)
        store.close()
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', default='build/live-market-v13')
    parser.add_argument('--request-limit', type=int, default=90)
    parser.add_argument('--timeout', type=int, default=1200)
    parser.add_argument('--replay-from', help='Reprocess captured responses without any network requests')
    parser.add_argument('--countries', nargs='+')
    parser.add_argument('--feeds-only', action='store_true', help='Use only the common default feeds in paired comparisons')
    arguments = parser.parse_args()
    result = check(arguments.directory, arguments.request_limit, arguments.timeout, arguments.replay_from,
                   arguments.countries, arguments.feeds_only)
    raise SystemExit(0 if result['positive_control_passed'] else 1)
