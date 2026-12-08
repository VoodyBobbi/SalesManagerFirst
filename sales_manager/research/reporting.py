"""Durable, user-facing market totals; transport details belong to diagnostics."""
import json
import time
from datetime import datetime

from .market import market_ranking
from .registry import market_source_names


MARKET_COOLDOWN_EXHAUSTED = 'source_cooldown_exhausted'
MARKET_COOLDOWN_REASONS = (MARKET_COOLDOWN_EXHAUSTED, 'source_cooldown', 'cooldown')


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
    if 'evidence_publishers' in coverage:
        return f" Источников подтверждения: {len(coverage['evidence_publishers'])}."
    if not coverage['sources_total']:
        return ''
    message = f" Данные получены из {coverage['sources_used']} источников."
    if coverage.get('cached_sources'):
        message += f" Только сохранённые данные: {len(coverage['cached_sources'])}."
    return message


def market_summary(store, run_id, countries, status=None, *, count=None, reason=None, outcome=None, rows=None):
    run = store.one('SELECT * FROM job_runs WHERE id=?', (run_id,)) if run_id else None
    coverage = source_coverage(store, run_id, market=True)
    if rows is None:
        rows = market_ranking(store, countries, limit=10,
                              scoped=store.get_setting('research.scoped_view', False))['rows']
    coverage['evidence_publishers'] = sorted({publisher for row in rows for publisher in row.get('publishers', ())})
    if count is None:
        count = len(rows)
    pending = rss_remaining = deferred = 0
    paused_until = 0
    if run:
        queue = store.one("""SELECT
            COALESCE(SUM(status IN ('pending','running')),0) AS pending,
            COALESCE(SUM(status='deferred'),0) AS deferred,
            MIN(CASE WHEN status='deferred' THEN MAX(COALESCE(json_extract(payload,'$.ready_at'),0),
                COALESCE(json_extract(payload,'$.lane_ready_at'),0)) END) AS ready_at,
            COALESCE(SUM(CASE WHEN status IN ('pending','running') AND json_valid(payload)
            THEN COALESCE(json_array_length(payload,'$.rss_remaining'),
                 MAX(0, COALESCE(json_extract(payload,'$.entries_selected'),0) -
                        COALESCE(json_extract(payload,'$.cursor'),0))) END),0) AS rss_remaining
            FROM job_queue WHERE run_id=?""", (run_id,))
        pending, rss_remaining, deferred = queue['pending'], queue['rss_remaining'], queue['deferred']
        # A provider-wide pause outlives the task that hit it, so the next
        # allowed check is the later of the task and the provider pause.
        paused = store.one("SELECT json_extract(value,'$.retry_until') AS retry_until FROM settings "
                           "WHERE key='search.gdelt_pause' AND json_valid(value)")
        paused_until = (paused['retry_until'] or 0) if paused else 0
        ready_at = max(queue['ready_at'] or 0, paused_until)
    else:
        ready_at = 0
    state = status or (run['status'] if run else 'idle')
    if reason is None:
        reason = run['reason'] if run else ''
    if outcome is None and run and state in ('complete', 'complete_partial'):
        diagnostic = store.one("SELECT message FROM job_diagnostics WHERE run_id=? AND provider='market' "
                               "AND json_valid(message) ORDER BY id DESC LIMIT 1", (run_id,))
        if diagnostic:
            outcome = json.loads(diagnostic['message']).get('outcome')
    cooling = state in ('complete', 'complete_partial', 'paused') and reason in MARKET_COOLDOWN_REASONS and not pending
    background = state == 'complete_partial' and reason == 'discovery_limited' and deferred and not pending
    if cooling:
        state = 'complete'
    if (pending or deferred) and state in ('complete', 'complete_partial') and not (background or cooling):
        state = 'paused' if deferred and not pending else 'interrupted'
        if state == 'paused':
            reason = 'cooldown'
    if state == 'running':
        message = f'Идёт исследование. Найдено товаров: {count} из 10.' + coverage_message(coverage)
    elif background:
        message = f'Результаты доступны. Найдено товаров: {count}.' + coverage_message(coverage)
        message += ' Сохранённые запросы продолжатся в фоне.'
    elif state == 'paused' and reason in ('cooldown', 'discovery_limited'):
        message = f'Исследование продолжается. Найдено товаров: {count}.' + coverage_message(coverage)
    elif state in ('paused', 'interrupted', 'failed'):
        state = 'interrupted' if state == 'paused' else state
        start = {'user': 'Поиск отменён.', 'error': 'Не удалось закончить поиск.'}
        saved = ' Найденные результаты сохранены. ' if reason == 'user' else ' Незавершённое исследование сохранено. '
        message = (start.get(reason, 'Работа прервана.') + saved +
                   f'Найдено товаров: {count}.')
        message += coverage_message(coverage)
    elif state in ('complete', 'complete_partial'):
        state = 'complete'
        exhausted = not cooling and not deferred and (
            reason == 'sources_exhausted' or (outcome is None and count < 10))
        message = 'Поиск завершён. ' + ('Доступные источники исчерпаны. ' if exhausted else '')
        message += f'Найдено товаров: {count}.'
        if cooling:
            # Coverage stayed limited by a pause, so do not claim exhaustive results.
            message += ' Охват ограничен: часть источников временно ограничила доступ или не ответила.'
            moment = datetime.fromtimestamp(ready_at) if 0 < ready_at - time.time() <= 7 * 86400 else None
            if moment:
                message += f' Следующая проверка после {moment:%d.%m в %H:%M}.'
        if 0 < count < 10:
            message += ' Для полного рейтинга недостаточно достоверных данных.'
        elif outcome == 'regional_coverage_incomplete':
            message += ' В рейтинге представлены данные только по части выбранных регионов.'
        elif outcome == 'limited_corroboration':
            message += ' Для части товаров пока недостаточно независимых подтверждений.'
        if not count:
            detail = {'no_qualifying_facts': ' Подходящих товаров по полученным данным нет.',
                      'no_source_data': ' Доступные источники не вернули публикаций.',
                      'sources_unavailable': ' Источники не предоставили данные из-за ошибок доступа.',
                      'insufficient_data': ' Для вывода недостаточно данных. Часть материалов недоступна.'}
            message += detail.get(outcome, '')
        message += coverage_message(coverage)
    else:
        message = ''
    return dict(run_id=run_id, status=state, count=count, pending=pending, rss_remaining=rss_remaining,
                deferred=deferred, next_check_at=ready_at if cooling else 0,
                message=message, **coverage)
