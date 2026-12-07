"""Verify that an official public workbook becomes attributable market evidence."""
import argparse
import json
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sales_manager.research.market import market_evidence
from sales_manager.research.safe_http import FetchError, TransientFetchError
from sales_manager.research.service import ResearchService
from sales_manager.research.statistics import RETAIL_TABLES
from sales_manager.storage import Store


def check():
    rows = []
    with TemporaryDirectory(prefix='smf-stat-live-') as folder:
        with closing(Store(Path(folder) / 'probe.sqlite3')) as store:
            service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
            for table in RETAIL_TABLES.values():
                if table.currency not in ('AZN', 'KGS'):
                    continue
                try:
                    service._market_retail_input(table.url, table.country, [table.country], lambda _: None)
                except TransientFetchError as exc:
                    rows.append({'country': table.country, 'status': 'unavailable', 'message': str(exc)})
                    continue
                except FetchError as exc:
                    rows.append({'country': table.country, 'status': 'source_or_format_error', 'message': str(exc)})
                    continue
                observations = store.query(
                    'SELECT DISTINCT product_id FROM market_observations WHERE country=?', (table.country,))
                verified = sum(any(source['url'] == table.url and source['excerpt']
                                   for source in market_evidence(store, row['product_id'], [table.country]))
                               for row in observations)
                rows.append({'country': table.country, 'status': 'pass' if verified else 'application_error',
                             'verified_products': verified})
    return rows


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    args = parser.parse_args()
    try:
        results = check()
    except Exception as exc:
        results = [{'status': 'application_error', 'message': str(exc), 'type': type(exc).__name__}]
    args.report.parent.mkdir(parents=True, exist_ok=True)
    report = json.dumps(results, ensure_ascii=False, indent=2)
    args.report.write_text(report + '\n', encoding='utf-8')
    print(report)
    statuses = {row['status'] for row in results}
    raise SystemExit(1 if 'application_error' in statuses else 0 if 'pass' in statuses
                     else 2 if statuses == {'unavailable'} else 1)
