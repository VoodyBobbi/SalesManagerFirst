"""Exercise the application's real source checks with a fresh database and no keys."""
import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sales_manager.research.registry import ADAPTERS
from sales_manager.research.providers import ANONYMOUS_KEYED_PROVIDERS, ProviderError
from sales_manager.research.service import ResearchService, SOURCE_PROBE_WORKERS
from sales_manager.storage import Store


class EmptySecrets:
    def get(self, name, default=''):
        return default


def probe(name):
    spec = ADAPTERS[name]
    if spec.commercial_access_reason:
        return {'provider': name, 'status': 'Коммерческий доступ не подтверждён', 'live': False,
                'message': spec.commercial_access_reason}
    if spec.keyed and name not in ANONYMOUS_KEYED_PROVIDERS:
        return {'provider': name, 'status': 'Требуется ключ', 'live': False}
    with TemporaryDirectory(prefix='smf-source-') as folder:
        store = Store(Path(folder) / 'probe.sqlite3')
        service = ResearchService(store, EmptySecrets())
        started = monotonic()
        try:
            try:
                result = service.test_provider(name, cancel=Event())
            except ProviderError as exc:
                return {'provider': name, 'status': 'Проверка не завершена', 'live': True, 'ok': False,
                        'reason': exc.diagnostic_reason, 'message': str(exc),
                        'seconds': round(monotonic() - started, 2)}
            setting = f'search.{name}_anonymous_status' if name in ANONYMOUS_KEYED_PROVIDERS else f'search.{name}_status'
            status = result['settings'].get(setting, {})
            return {'provider': name, 'status': status.get('status', 'Неактивен'), 'live': True,
                    'ok': bool(status.get('operation_verified')), 'message': result['message'],
                    'reason': status.get('reason'), 'http_status': status.get('http_status'),
                    'seconds': round(monotonic() - started, 2)}
        finally:
            store.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', nargs='?', type=Path)
    parser.add_argument('--sources', nargs='+', choices=tuple(ADAPTERS), default=tuple(ADAPTERS))
    args = parser.parse_args()
    with ThreadPoolExecutor(max_workers=SOURCE_PROBE_WORKERS) as pool:
        rows = list(pool.map(probe, args.sources))
    report = json.dumps(rows, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding='utf-8')
    print(report)
