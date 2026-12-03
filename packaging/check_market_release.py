"""Explicit live market check, isolated from the user's database and credentials.

Run from the project root. Results and restartable state stay in build/.
This is deliberately not part of pytest and never connects a personal account.
"""
import argparse
import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sales_manager.research.geography import DEFAULT_COUNTRIES
from sales_manager.research.service import ResearchService
from sales_manager.core.diagnostics import configure_diagnostics
from sales_manager.storage import Store


class NoCredentials:
    def get(self, name, default=''):
        return default


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name', nargs='?', default='run')
    parser.add_argument('--countries', nargs='+', choices=DEFAULT_COUNTRIES, default=list(DEFAULT_COUNTRIES))
    parser.add_argument('--timeout', type=float, default=310)
    args = parser.parse_args()
    if not args.name.isalnum():
        parser.error('name must be alphanumeric')
    directory = ROOT / 'build' / 'live-market-release' / args.name
    directory.mkdir(parents=True, exist_ok=True)
    configure_diagnostics(directory)
    store = Store(directory / 'market.sqlite3')
    store.set_setting('search.request_limit', 100)
    service = ResearchService(store, NoCredentials())
    cancel = threading.Event()
    timer = threading.Timer(args.timeout, cancel.set)
    timer.daemon = True
    started = time.monotonic()
    printed = [0.0]

    def progress(message):
        if time.monotonic() - printed[0] >= 15:
            printed[0] = time.monotonic()
            print(f'{time.monotonic() - started:.0f}s: {message}', flush=True)

    timer.start()
    try:
        result = service.research_market(args.countries, progress, cancel)
        passes = 1
        while result['status'] == 'paused' and not cancel.is_set():
            row = store.one("""SELECT MIN(MAX(COALESCE(json_extract(payload,'$.ready_at'),0),
                COALESCE(json_extract(payload,'$.lane_ready_at'),0))) ready
                FROM job_queue WHERE run_id=? AND status IN ('pending','deferred')""", (result['run_id'],))
            if cancel.wait(max(0.1, (row['ready'] or 0) - time.time())):
                break
            result = service.resume_market(result['run_id'], args.countries, progress, cancel)
            passes += 1
        ranking = result.pop('ranking', None) or service.market_ranking(args.countries)
        represented = {item['country'] for row in ranking['rows'] for item in row.get('index_inputs', ())
                       if item.get('index') is not None}
        result.update(elapsed_seconds=round(time.monotonic() - started, 2),
                      scope='live public sources only', countries=args.countries, diagnostic_timeout=args.timeout,
                      passes=passes, countries_with_ranked_evidence=sorted(represented),
                      positive_control_passed=bool(result['status'] == 'complete' and ranking['rows']
                          and set(args.countries) <= represented and len(result.get('live_sources', ())) > 1),
                      rows=ranking['rows'], caption=ranking['caption'],
                      pending_sources=store.query("SELECT json_extract(payload,'$.provider') provider,COUNT(*) tasks FROM job_queue WHERE run_id=? AND status!='done' GROUP BY provider", (result['run_id'],)),
                      source_statuses={name: {key: value for key, value in status.items() if key != 'key_hash'}
                                       for name, status in service.provider_statuses().items()})
        (directory / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({key: result[key] for key in ('status', 'count', 'sources_used', 'sources_total', 'requests', 'message', 'elapsed_seconds')}, ensure_ascii=False), flush=True)
        print(json.dumps([row['name'] for row in ranking['rows']], ensure_ascii=False), flush=True)
        return result['positive_control_passed']
    finally:
        timer.cancel()
        store.close()


if __name__ == '__main__':
    raise SystemExit(0 if main() else 1)
