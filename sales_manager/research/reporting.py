"""Durable, user-facing market totals; transport details belong to diagnostics."""
from .market import market_ranking
from .registry import market_source_names


def source_coverage(store, run_id, *, market=False):
    planned = {row['provider']: row for row in store.query(
        'SELECT provider,live,cached FROM job_source_coverage WHERE run_id=?', (run_id,))}
    responded = {row['provider'] for row in store.query(
        'SELECT provider FROM job_source_responses WHERE run_id=?', (run_id,))}
    if market:
        responded &= set(market_source_names()) | planned.keys()
    used = [(name, planned.get(name, {})) for name in responded]
    sources = planned.keys() | responded
    return dict(sources_used=len(responded), sources_total=len(sources),
                planned_sources=sorted(sources), successful_sources=sorted(responded),
                live_sources=sorted(name for name, row in used if row.get('live')),
                cached_sources=sorted(name for name, row in used if row.get('cached') and not row.get('live')))


def coverage_message(coverage):
    if not coverage['sources_total']:
        return ''
    message = f" Данные получены из {coverage['sources_used']} источников."
    if coverage.get('cached_sources'):
        message += f" Только сохранённые данные: {len(coverage['cached_sources'])}."
    return message


def market_summary(store, run_id, countries, status=None, *, count=None):
    run = store.one('SELECT * FROM job_runs WHERE id=?', (run_id,)) if run_id else None
    coverage = source_coverage(store, run_id, market=True)
    if count is None:
        count = len(market_ranking(store, countries, limit=10)['rows'])
    pending = rss_remaining = 0
    if run:
        queue = store.one("""SELECT COUNT(*) AS pending, COALESCE(SUM(CASE WHEN json_valid(payload)
            THEN json_array_length(payload,'$.rss_remaining') END),0) AS rss_remaining
            FROM job_queue WHERE run_id=? AND status!='done'""", (run_id,))
        pending, rss_remaining = queue['pending'], queue['rss_remaining']
    state = status or (run['status'] if run else 'idle')
    if pending and state in ('complete', 'complete_partial'):
        state = 'interrupted'
    if state == 'running':
        message = f'Идёт исследование. Найдено товаров: {count} из 10.' + coverage_message(coverage)
    elif state in ('paused', 'interrupted', 'failed'):
        state = 'interrupted' if state == 'paused' else state
        message = ('Работа прервана. Незавершённое исследование сохранено для восстановления. '
                   f'Найдено товаров: {count}. Заданий в очереди: {pending}.')
        if rss_remaining:
            message += f' В выдаче RSS ожидают обработки ещё {rss_remaining} публикаций.'
        message += coverage_message(coverage)
    elif state in ('complete', 'complete_partial'):
        state = 'complete'
        exhausted = count < 10 or (run and run['reason'] == 'sources_exhausted')
        message = 'Поиск завершён. ' + ('Доступные источники исчерпаны. ' if exhausted else '')
        message += f'Найдено товаров: {count}.'
        message += coverage_message(coverage)
    else:
        message = ''
    return dict(run_id=run_id, status=state, count=count, pending=pending, rss_remaining=rss_remaining,
                message=message, **coverage)
