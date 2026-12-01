"""Durable, user-facing market totals; transport details belong to diagnostics."""
import json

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


def market_summary(store, run_id, countries, status=None, *, count=None, reason=None, outcome=None):
    run = store.one('SELECT * FROM job_runs WHERE id=?', (run_id,)) if run_id else None
    coverage = source_coverage(store, run_id, market=True)
    if count is None:
        count = len(market_ranking(store, countries, limit=10)['rows'])
    pending = rss_remaining = deferred = 0
    if run:
        queue = store.one("""SELECT
            COALESCE(SUM(status IN ('pending','running')),0) AS pending,
            COALESCE(SUM(status='deferred'),0) AS deferred,
            COALESCE(SUM(CASE WHEN status IN ('pending','running') AND json_valid(payload)
            THEN COALESCE(json_array_length(payload,'$.rss_remaining'),
                 MAX(0, COALESCE(json_extract(payload,'$.entries_selected'),0) -
                        COALESCE(json_extract(payload,'$.cursor'),0))) END),0) AS rss_remaining
            FROM job_queue WHERE run_id=?""", (run_id,))
        pending, rss_remaining, deferred = queue['pending'], queue['rss_remaining'], queue['deferred']
    state = status or (run['status'] if run else 'idle')
    if reason is None:
        reason = run['reason'] if run else ''
    if outcome is None and run and state in ('complete', 'complete_partial'):
        diagnostic = store.one("SELECT message FROM job_diagnostics WHERE run_id=? AND provider='market' "
                               "AND json_valid(message) ORDER BY id DESC LIMIT 1", (run_id,))
        if diagnostic:
            outcome = json.loads(diagnostic['message']).get('outcome')
    if pending and state in ('complete', 'complete_partial'):
        state = 'interrupted'
    if state == 'running':
        message = f'Идёт исследование. Найдено товаров: {count} из 10.' + coverage_message(coverage)
    elif state == 'paused' and reason in ('cooldown', 'discovery_limited'):
        stage = ('Ожидаем ответа источников.' if reason == 'cooldown' else 'Продолжим поиск следующим проходом.')
        message = (f'{stage} Найдено товаров: {count}. Ожидают продолжения заданий: {pending + deferred}.'
                   + coverage_message(coverage))
        if reason == 'cooldown' and not count:
            access = store.one("""SELECT message FROM job_diagnostics WHERE run_id=? AND provider='tavily'
                AND message LIKE 'TAVILY · %' ORDER BY id DESC LIMIT 1""", (run_id,))
            if access:
                message += ' Tavily: ' + access['message'].removeprefix('TAVILY · ')
    elif state in ('paused', 'interrupted', 'failed'):
        state = 'interrupted' if state == 'paused' else state
        start = {'user': 'Поиск отменён.', 'time_limit': 'Достигнут лимит времени.',
                 'pass_limit': 'Достигнут лимит прохода.',
                 'request_limit': 'Достигнут лимит запросов.', 'error': 'Поиск прерван из-за технической ошибки.'}
        saved = ' Найденные результаты сохранены. ' if reason == 'user' else ' Незавершённое исследование сохранено. '
        message = (start.get(reason, 'Работа прервана.') + saved +
                   f'Найдено товаров: {count}. Заданий в очереди: {pending}.')
        if rss_remaining:
            message += f' В выдаче RSS ожидают обработки ещё {rss_remaining} публикаций.'
        message += coverage_message(coverage)
    elif state in ('complete', 'complete_partial'):
        state = 'complete'
        exhausted = not deferred and (reason == 'sources_exhausted' or (outcome is None and count < 10))
        message = 'Поиск завершён. ' + ('Доступные источники исчерпаны. ' if exhausted else '')
        message += f'Найдено товаров: {count}.'
        if 0 < count < 10:
            message += ' Для полного рейтинга недостаточно достоверных данных.'
        elif outcome == 'regional_coverage_incomplete':
            message += ' В рейтинге представлены данные только по части выбранных регионов.'
        if not count:
            detail = {'no_qualifying_facts': ' Подходящих товаров по полученным данным нет.',
                      'no_source_data': ' Доступные источники не вернули публикаций.',
                      'sources_unavailable': ' Источники не предоставили данные из-за ошибок доступа.',
                      'insufficient_data': ' Для вывода недостаточно данных. Часть материалов недоступна.'}
            message += detail.get(outcome, '')
            access = store.one("""SELECT message FROM job_diagnostics WHERE run_id=? AND provider='tavily'
                AND message LIKE 'TAVILY · %' ORDER BY id DESC LIMIT 1""", (run_id,))
            if access:
                message += ' Tavily: ' + access['message'].removeprefix('TAVILY · ')
        if reason == 'discovery_limited':
            message += ' Достигнут предел расширения поиска. Отобранные публикации обработаны.'
        if deferred:
            message += f' Отложено заданий: {deferred}.'
        message += coverage_message(coverage)
    else:
        message = ''
    return dict(run_id=run_id, status=state, count=count, pending=pending, rss_remaining=rss_remaining, deferred=deferred,
                message=message, **coverage)
