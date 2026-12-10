"""Durable, user-facing market totals; transport details belong to diagnostics."""
import json
import math
import time
from datetime import datetime

from .extraction import domain_of
from .market import market_ranking
from .registry import market_source_names


MARKET_COOLDOWN_EXHAUSTED = 'source_cooldown_exhausted'
MARKET_COOLDOWN_REASONS = (MARKET_COOLDOWN_EXHAUSTED, 'source_cooldown', 'cooldown')


def market_source_lane(task):
    phase = task.get('phase')
    if phase == 'market_page':
        url = (task.get('result') or {}).get('url', '')
    elif phase == 'search':
        if not (task.get('rss_input') or task.get('public_page')):
            return ('adapter', task['provider']) if task.get('provider') else None
        url = task.get('query', '')
    else:
        return None
    try:
        domain = domain_of(url)
    except ValueError:
        return None
    return ('site', domain) if domain else None


def _deadline(value):
    return value if isinstance(value, (int, float)) and math.isfinite(value) else 0


def market_recovery_at(store, run_id, *, deferred_only=False, provider_status=None):
    """Return the earliest task deadline after applying only its own lane's pause."""
    tasks = store.query("""SELECT status,payload FROM job_queue WHERE run_id=? AND json_valid(payload)
        AND (status IN ('pending','deferred','running') OR json_extract(payload,'$.lane_ready_at')>?)""",
                        (run_id, time.time()))
    cooldown = {}
    eligible = []
    for row in tasks:
        payload = json.loads(row['payload'])
        if not isinstance(payload, dict):
            continue
        lane = market_source_lane(payload)
        lane_due = _deadline(payload.get('lane_ready_at'))
        if lane:
            cooldown[lane] = max(cooldown.get(lane, 0), lane_due)
        if row['status'] == 'deferred' or (
                not deferred_only and row['status'] in ('pending', 'running')):
            eligible.append((lane, max(_deadline(payload.get('ready_at')), lane_due)))
    for lane in {lane for lane, _ in eligible if lane and lane[0] == 'adapter'}:
        name = lane[1]
        state = provider_status(name) if provider_status else store.get_setting(f'search.{name}_status', {})
        if isinstance(state, dict):
            cooldown[lane] = max(cooldown[lane], _deadline(state.get('retry_until')))
        if name == 'gdelt':
            pause = store.get_setting('search.gdelt_pause', {})
            if isinstance(pause, dict):
                cooldown[lane] = max(cooldown[lane], _deadline(pause.get('retry_until')))
    return min((max(due, cooldown.get(lane, 0)) for lane, due in eligible), default=None)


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


def market_summary(store, run_id, countries, status=None, *, count=None, reason=None, outcome=None, rows=None,
                   provider_status=None):
    run = store.one('SELECT * FROM job_runs WHERE id=?', (run_id,)) if run_id else None
    coverage = source_coverage(store, run_id, market=True)
    if rows is None:
        rows = market_ranking(store, countries, limit=10,
                              scoped=store.get_setting('research.scoped_view', False))['rows']
    coverage['evidence_publishers'] = sorted({publisher for row in rows for publisher in row.get('publishers', ())})
    if count is None:
        count = len(rows)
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
    cooling = state in ('complete', 'complete_partial', 'paused') and reason in MARKET_COOLDOWN_REASONS and not pending
    background = state == 'complete_partial' and reason == 'discovery_limited' and deferred and not pending
    ready_at = (market_recovery_at(store, run_id, deferred_only=True, provider_status=provider_status) or 0
                if deferred else 0)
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
    elif state == 'paused' and reason in ('cooldown', 'discovery_limited'):
        message = f'Поиск приостановлен. Найдено товаров: {count}.' + coverage_message(coverage)
    elif state in ('paused', 'interrupted', 'failed'):
        state = 'interrupted' if state == 'paused' else state
        start = {'user': 'Поиск отменён.', 'error': 'Не удалось закончить поиск.'}
        saved = ' Найденные результаты сохранены. ' if reason == 'user' else ' Незавершённое исследование сохранено. '
        message = (start.get(reason, 'Работа прервана.') + saved +
                   f'Найдено товаров: {count}.')
        message += coverage_message(coverage)
    elif state in ('complete', 'complete_partial'):
        state = 'complete'
        exhausted = not cooling and not deferred and outcome not in ('sources_unavailable', 'insufficient_data') and (
            reason == 'sources_exhausted' or (outcome is None and count < 10))
        message = 'Поиск завершён. ' + ('Доступные источники исчерпаны. ' if exhausted else '')
        message += f'Найдено товаров: {count}.'
        if cooling:
            message = f'Охват ограничен. Найдено товаров: {count}.'
            moment = datetime.fromtimestamp(ready_at) if 0 < ready_at - time.time() <= 7 * 86400 else None
            if moment:
                message += f' Следующая проверка после {moment:%d.%m в %H:%M}.'
        elif outcome == 'regional_coverage_incomplete':
            message += ' Часть регионов без подтверждений.'
        elif outcome == 'limited_corroboration':
            message += ' Часть товаров требует подтверждения.'
        elif not count:
            detail = {'no_qualifying_facts': ' Спрос не подтверждён.',
                      'no_source_data': ' Публикаций нет.',
                      'sources_unavailable': ' Источники недоступны.',
                      'insufficient_data': ' Недостаточно данных.'}
            message += detail.get(outcome, '')
        message += coverage_message(coverage)
    else:
        message = ''
    return dict(run_id=run_id, status=state, count=count, pending=pending, rss_remaining=rss_remaining,
                deferred=deferred, next_check_at=ready_at,
                message=message, **coverage)
