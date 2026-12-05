"""Reproducible index of observed demand on the selected markets."""
from collections import defaultdict
from math import exp, log, isfinite
from statistics import median

from .geography import canonical_countries


INDEX_VERSION = 'demand-index-v6'
WEIGHTS = {'level': .65, 'change': .25, 'trade': .10}
LEVEL_METRICS = frozenset({'sales', 'purchases', 'orders', 'searches'})
CHANGE_SCALE = 25
HALF_LIFE_DAYS = 180


def _freshness(day, as_of):
    return exp(-log(2) * max(0, (as_of - day).days) / HALF_LIFE_DAYS)


def _median_rank(value, sample):
    """Midrank with shrinkage towards the midpoint for small samples."""
    n = len(sample)
    if n < 2:
        return 0.0
    position = (sum(other < value for other in sample) + .5 * sum(other == value for other in sample)) / n
    return (position - .5) * 2 * n / (n + 2)


def _evidence_ids(items):
    return sorted({item['source_id'] for item in items})


def market_index(facts, countries, as_of):
    """Score comparable, measured demand; absent dimensions contribute nothing.

    An unquantifiable confirmed signal is retained as evidence, not a numeric rank.
    The index is relative, not a market-share estimate.
    """
    by_group = defaultdict(list)
    strata = defaultdict(lambda: defaultdict(list))
    # Duplicate editions retain their references, but cannot skew a median.
    events = {}
    selected_countries = set(canonical_countries(countries))
    for fact in facts:
        if fact['country'] not in selected_countries:
            continue
        key = (fact['product_id'], fact['country'], fact['event_key'])
        current = events.get(key)
        if current is None or (fact['fact_date'], -fact['source_id']) > (current['fact_date'], -current['source_id']):
            events[key] = fact
    for fact in events.values():
        product_id = fact['product_id']
        by_group[product_id, fact['country']].append(fact)
        metric = fact['metric']
        if ((metric in LEVEL_METRICS or (metric == 'imports' and fact['unit'] == 'USD'))
                and fact['comparable'] and fact['measured']
                and type(fact['value']) in (int, float) and isfinite(fact['value'])):
            key = (fact['country'], metric, fact['unit'], fact['period'])
            strata[key][product_id].append(fact)

    comparisons = defaultdict(list)
    for key, groups in strata.items():
        if len(groups) < 2:
            continue
        values = {pid: median({entry['value'] for entry in items}) for pid, items in groups.items()}
        for pid, value in values.items():
            items = groups[pid]
            day = max(item['fact_date'] for item in items)
            comparisons[pid, key[0]].append({
                'metric': key[1], 'unit': key[2], 'period': key[3], 'value': value,
                'cohort': values, 'sample': len(values), 'source_ids': _evidence_ids(items),
                'signal': _median_rank(value, list(values.values())) * _freshness(day, as_of),
                'date': day.isoformat(),
            })

    by_product = defaultdict(list)
    for (pid, country), items in by_group.items():
        observed = [item for item in items if item['metric'] not in ('demand_decline', 'imports')]
        if not observed:
            continue
        level, trade = {}, None
        for comparison in sorted(comparisons[pid, country], key=lambda item: (item['date'], item['sample']), reverse=True):
            if comparison['metric'] == 'imports':
                trade = trade or comparison
            else:
                level.setdefault(comparison['metric'], comparison)
        # Search interest is an indirect measure. Prefer actual transactions.
        realized = [level[metric] for metric in ('sales', 'purchases', 'orders') if metric in level]
        level_inputs = realized or list(level.values())
        level_signal = median(item['signal'] for item in level_inputs) if level_inputs else 0
        changes = [item for item in items if item['change'] is not None and isfinite(item['change'])
                   and ((item['measured'] and type(item['value']) in (int, float)
                         and isfinite(item['value']) and item['metric'] != 'public_signal')
                        or (level_inputs and item['metric'] == 'demand_decline'))]
        if changes:
            # Allow older publications about the same reporting interval, but
            # do not mix a historical shift into the current direction.
            newest = max(item['fact_date'] for item in changes)
            changes = [item for item in changes if (newest - item['fact_date']).days <= 45]
        unique_changes = {}
        for item in changes:
            identity = (item['metric'], item['period'] or item['fact_date'].isoformat(),
                        item['change'], item['measured'])
            existing = unique_changes.get(identity)
            if existing is None or (existing['limited_scope'] and not item['limited_scope']):
                unique_changes[identity] = item
        changes = list(unique_changes.values())
        signals = []
        for item in changes:
            change = item['change']
            strength = change / (abs(change) + CHANGE_SCALE) if item['measured'] else .25 * change
            scope = .5 if item['limited_scope'] else 1
            signals.append(strength * scope * _freshness(item['fact_date'], as_of))
        change_signal = median(signals) if signals else 0
        contradictory = any(value < 0 for value in signals) and any(value > 0 for value in signals)
        trade_signal = trade['signal'] if trade is not None else 0
        dimensions = {}
        if level_inputs:
            dimensions['level'] = level_signal
        if signals:
            dimensions['change'] = change_signal
        # Import volume alone cannot produce a demand index.
        if dimensions and trade is not None:
            dimensions['trade'] = trade_signal
        total_weight = sum(WEIGHTS[key] for key in dimensions)
        index = (50 + 50 * sum(WEIGHTS[key] * value for key, value in dimensions.items()) / total_weight
                 if total_weight else None)
        by_product[pid].append({
            'country': country, 'index': index, 'dimensions': dimensions,
            'level': level_inputs,
            'change': [{'source_id': item['source_id'], 'metric': item['metric'], 'period': item['period'],
                        'value': item['value'], 'direction': item['change'], 'signal': signal,
                        'scope': item.get('scope', '')}
                       for item, signal in zip(changes, signals)],
            'trade': trade, 'activity_sources': _evidence_ids(observed),
            'independent_publishers': len({item['publisher'] for item in observed}),
            'measured': any(item['measured'] for item in observed), 'contradictory': contradictory,
        })

    results = {}
    for pid, markets in by_product.items():
        markets.sort(key=lambda item: item['country'])
        contradicts = any(item['contradictory'] for item in markets)
        covered = len(markets) == len(selected_countries)
        corroborated = all(item['independent_publishers'] >= 2 and item['measured'] for item in markets)
        confidence = ('высокая' if covered and corroborated and not contradicts
                      and all(item['level'] for item in markets)
                      else 'средняя' if covered and not contradicts
                      and all(item['measured'] for item in markets) else 'ограниченная')
        quantified = [item['index'] for item in markets if item['index'] is not None]
        coverage = len(quantified) / len(selected_countries)
        score = sum(quantified) / len(quantified) if quantified else None
        if len(quantified) != len(markets):
            confidence = 'ограниченная'
        results[pid] = {'demand_percent': round(max(0, min(100, score)), 1) if score is not None else None,
                        'confidence': confidence,
                        'index_inputs': markets, 'index_version': INDEX_VERSION,
                        'country_coverage': coverage}
    return results
