"""Opt-in real market check, isolated from user data, accounts and credentials."""
import argparse
import hashlib
import json
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sales_manager.research import ResearchService
from sales_manager.research.market import market_evidence
from sales_manager.research.providers import ANONYMOUS_KEYED_PROVIDERS, KEYED_PROVIDERS, KEYLESS_PROVIDERS, RSSProvider
from sales_manager.research.safe_http import FetchError, FetchResult
from sales_manager.storage import Store


class EmptySecrets:
    def get(self, key, default=''):
        return default


def check(directory, request_limit=90, timeout=1200, replay_from=None, countries=None, feeds_only=False):
    from sales_manager.core.diagnostics import configure_diagnostics
    countries = countries or ['Россия']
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
    service = ResearchService(store, EmptySecrets())
    if feeds_only:
        inputs = RSSProvider.market_inputs
        RSSProvider.market_inputs = lambda provider, scope: (
            entry for entry in inputs(provider, scope) if not entry[2])
    recorded = {}
    replay_root = Path(replay_from).resolve() if replay_from else None
    if replay_root:
        replay_report = json.loads((replay_root / 'result.json').read_text(encoding='utf-8'))
        recorded = {item['url']: item for item in replay_report['transport']}

    def replay(url):
        entry = recorded.get(url)
        if not entry or 'snapshot' not in entry:
            raise FetchError('Нет сохранённого ответа: ' + url)
        content_type = entry.get('content_type', '')
        charset = re.search(r'charset=["\']?([\w.-]+)', content_type, re.I)
        return FetchResult(entry.get('resolved_url', url), entry['status'],
                           (replay_root / 'responses' / entry['snapshot']).read_bytes(),
                           content_type, charset[1] if charset else 'utf-8')
    requests = []
    progress = []
    before_usage = store.one('SELECT COUNT(*) n FROM usage_log')['n']

    def capture(method):
        def fetch(url):
            request = {'url': url, 'started_at': datetime.now(timezone.utc).isoformat()}
            started = time.monotonic()
            try:
                response = method(url)
                body = response.content
                name = hashlib.sha256(response.url.encode()).hexdigest() + '.txt'
                (snapshots / name).write_bytes(body)
                request.update(status=response.status, resolved_url=response.url,
                               content_type=response.content_type, bytes=len(body), snapshot=name)
                if replay_root:
                    request['replayed'] = True
                return response
            except Exception as exc:
                request['error'] = type(exc).__name__ + ': ' + str(exc)
                raise
            finally:
                request['seconds'] = round(time.monotonic() - started, 3)
                requests.append(request)
        return fetch

    # Capture only real transport responses; the application still enforces robots,
    # validated public DNS, TLS, byte limits, caching and its persistent task queue.
    service.fetcher.fetch = capture(replay if replay_root else service.fetcher.fetch)
    service.fetcher.fetch_document = capture(replay if replay_root else service.fetcher.fetch_document)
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
        if feeds_only:
            RSSProvider.market_inputs = inputs
        ranking = result.pop('ranking', None) or service.market_ranking(countries)
        result.update(
            checked_at=datetime.now(timezone.utc).isoformat(),
            seconds=round(time.monotonic() - started, 3),
            cpu_seconds=round(time.process_time() - cpu_started, 3),
            countries=countries, providers=sorted(providers), feed_urls=RSSProvider.DEFAULT_URLS,
            mode='reprocessed_saved_responses' if replay_root else 'live_network',
            replay_source=str(replay_root) if replay_root else None,
            network_attempts=0 if replay_root else len(requests),
            replay_missing=sum('Нет сохранённого ответа' in item.get('error', '') for item in requests),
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
            transport=requests, progress=progress,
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
