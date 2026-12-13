"""Exercise official directory discovery and published workbook adapters with an empty database."""
import argparse
import json
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sales_manager.research.market import market_evidence
from sales_manager.research.geography import canonical_countries
from sales_manager.research.public_sources import statistics_publisher_url
from sales_manager.research.safe_http import FetchError, TransientFetchError
from sales_manager.research.service import ResearchService
from sales_manager.research.statistics import RETAIL_TABLES
from sales_manager.storage import Store


def verified_documents(store, country):
    observations = store.query(
        'SELECT DISTINCT product_id FROM market_observations WHERE country=?', (country,))
    documents = {}
    for row in observations:
        for source in market_evidence(store, row['product_id'], [country]):
            if source['excerpt']:
                entry = documents.setdefault(source['url'], {'products': 0, 'excerpt': source['excerpt'][:300]})
                entry['products'] += 1
    return documents


def discovery_checks(service, countries):
    rss = service._providers()['rss']
    tasks = [service._market_feed_task(url, kind, country, countries, prefix)
             for url, kind, country, prefix in rss.market_inputs(countries) if kind == 'statistics_directory']
    # Keep the production queue and its directory and portal handlers. Expose only the directory
    # transport so unrelated news searches cannot contribute evidence during this check.
    result = service._run('market', None, countries, tasks, {'rss': SimpleNamespace(fetch=rss.fetch)},
                          lambda _: None, None)
    queued = service.store.query('SELECT payload, status, error FROM job_queue WHERE run_id=? ORDER BY id',
                                 (result['run_id'],))
    for country in countries:
        portals, fetched_links, errors = [], [], []
        hard_error = unavailable = unfinished = False
        for row in queued:
            task = json.loads(row['payload'])
            if task.get('country') != country or task.get('rss_input') not in ('statistics_directory', 'statistics_portal'):
                continue
            if task['rss_input'] == 'statistics_portal' and not task.get('statistics_depth'):
                portals.append(task['query'])
            if task.get('statistics_depth') and row['status'] == 'done' and task.get('outcome') == 'processed':
                fetched_links.append(task['query'])
            if row['error']:
                errors.append({'url': task['query'], 'message': row['error']})
            if task.get('failure_kind') in ('TransientFetchError', 'DnsFetchError'):
                unavailable = True
            elif row['status'] == 'failed':
                hard_error = True
            elif row['status'] != 'done':
                unfinished = True
        evidence = {url: details for url, details in verified_documents(service.store, country).items()
                    if any(statistics_publisher_url(url, portal) for portal in portals)}
        if hard_error:
            status = 'source_or_format_error'
        elif unavailable:
            status = 'unavailable'
        elif unfinished:
            status = 'incomplete'
        else:
            status = 'pass' if evidence else 'no_evidence'
        yield {'check': 'directory_discovery', 'country': country, 'status': status,
               'portals': portals, 'fetched_links': fetched_links, 'documents': evidence, 'errors': errors}


def exit_code(rows):
    statuses = {row['status'] for row in rows}
    if not statuses or statuses - {'pass', 'unavailable', 'incomplete'}:
        return 1
    return 0 if statuses == {'pass'} else 2


def check(countries=None):
    if countries is None:
        countries = list(dict.fromkeys(table.country for table in RETAIL_TABLES.values()))
    rows = []
    with TemporaryDirectory(prefix='smf-stat-live-') as folder:
        with closing(Store(Path(folder) / 'discovery.sqlite3')) as store:
            service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
            rows.extend(discovery_checks(service, countries))
        with closing(Store(Path(folder) / 'workbooks.sqlite3')) as store:
            service = ResearchService(store, SimpleNamespace(get=lambda name, default='': default))
            for table in RETAIL_TABLES.values():
                if table.country not in countries:
                    continue
                row = {'check': 'workbook_adapter', 'country': table.country, 'url': table.url}
                try:
                    service._market_retail_input(table.url, table.country, [table.country], lambda _: None)
                except TransientFetchError as exc:
                    row.update(status='unavailable', message=str(exc))
                except FetchError as exc:
                    row.update(status='source_or_format_error', message=str(exc))
                else:
                    document = verified_documents(store, table.country).get(table.url, {})
                    row.update(status='pass' if document else 'no_evidence',
                               verified_products=document.get('products', 0))
                rows.append(row)
    return rows


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    parser.add_argument('--countries', nargs='+',
                        help='Supported country names or ISO codes; defaults to countries with retail workbooks.')
    args = parser.parse_args()
    if args.countries and any(not canonical_countries([value]) for value in args.countries):
        parser.error('Unsupported market in --countries')
    try:
        results = check(canonical_countries(args.countries) if args.countries else None)
    except Exception as exc:
        results = [{'status': 'application_error', 'message': str(exc), 'type': type(exc).__name__}]
    args.report.parent.mkdir(parents=True, exist_ok=True)
    report = json.dumps(results, ensure_ascii=False, indent=2)
    args.report.write_text(report + '\n', encoding='utf-8')
    print(report)
    raise SystemExit(exit_code(results))
