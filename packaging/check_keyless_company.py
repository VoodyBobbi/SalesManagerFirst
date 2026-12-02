"""Opt-in positive control: actual autonomous buyer search, on a fresh isolated database."""
import argparse
import json
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sales_manager.research.service import ResearchService
from sales_manager.core.company_listing import visible_companies
from sales_manager.storage.store import Store


class EmptySecrets:
    def get(self, name, default=''):
        return default


def check(product_name, countries, timeout):
    with TemporaryDirectory(prefix='smf-keyless-check-') as folder:
        store = Store(Path(folder) / 'probe.sqlite3')
        service = ResearchService(store, EmptySecrets())
        product = store.ensure_product(product_name)
        cancel = threading.Event()
        timer = threading.Timer(timeout, cancel.set)
        started = time.monotonic()
        timer.start()
        try:
            # No manual URL, prior company, API key or GigaChat.
            result = service.find_companies(product['id'], countries, cancel=cancel)
            while result['status'] == 'paused' and not cancel.is_set():
                row = store.one("""SELECT MIN(COALESCE(json_extract(payload,'$.ready_at'),0)) ready
                    FROM job_queue WHERE run_id=? AND status IN ('pending','deferred')""", (result['run_id'],))
                if cancel.wait(max(0.1, (row['ready'] or 0) - time.time())):
                    break
                result = service.resume_companies(result['run_id'], product['id'], countries, cancel=cancel)
            cards = visible_companies(store, product['id'], ready_only=True, run_id=result['run_id'])
            result['buyers'] = [{k: row[k] for k in ('name', 'url', 'country', 'reason', 'source_ids')}
                                for row in cards]
            result['ai_usage'] = store.one("SELECT COUNT(*) n FROM usage_log WHERE provider='gigachat'")['n']
            result['positive_control_passed'] = bool(result['status'] == 'complete' and cards
                and all(row['country'] in countries for row in cards) and not result['ai_usage'])
        except Exception as exc:
            result = {'status': 'error', 'error': type(exc).__name__ + ': ' + str(exc),
                      'positive_control_passed': False}
        finally:
            timer.cancel()
            store.close()
        result['seconds'] = round(time.monotonic() - started, 2)
        return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--product', default='мука')
    parser.add_argument('--countries', nargs='+', default=['Россия'])
    parser.add_argument('--timeout', type=float, default=300)
    args = parser.parse_args()
    result = check(args.product, args.countries, args.timeout)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result['positive_control_passed'] else 1)
