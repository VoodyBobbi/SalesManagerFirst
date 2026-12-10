"""Reproducible index of observed demand on the selected markets."""
import re
from collections import defaultdict
from math import exp, floor, isfinite, log, log10
from statistics import median

from .geography import canonical_countries


INDEX_VERSION = 'demand-index-v8'
WEIGHTS = {'level': .65, 'change': .25, 'trade': .10}
LEVEL_METRICS = frozenset({'sales', 'purchases', 'orders', 'searches'})
CHANGE_SCALE = 25
HALF_LIFE_DAYS = 180
# Keep the direction of a published estimate while shrinking its signal
# toward neutral. This is a fixed scoring choice, not a statistical error bar.
APPROXIMATE_WEIGHT = .75
_SELLER_ROLE = r'(?i:\b(?:продавец|ритейлер|ретейлер|магазин|торговая сеть|компания|производитель|seller|retailer|manufacturer)\s+)'
_SELLER_NAME = r'(?P<name>«[^»\n]{2,60}»|"[^"\n]{2,60}"|[A-ZА-ЯЁ][\w-]*(?:\s+[A-ZА-ЯЁ][\w-]*){0,2})'
_SELLER_MEASUREMENT = re.compile(_SELLER_ROLE + _SELLER_NAME +
                                 r'(?i:\s+(?:продал[аи]?|реализовал[аи]?|отгрузил[аи]?|закупил[аи]?|купил[аи]?|'
                                 r'заказал[аи]?|sold|shipped|bought|ordered)\b)')
_SELLER_REPORT = re.compile(_SELLER_ROLE + _SELLER_NAME +
                             r'(?i:\s+(?:сообщил[аи]?|представил[аи]?|опубликовал[аи]?)'
                             r'\s+(?:свои\s+)?(?:результаты|итоги|отч[её]т)\s*[.!?])')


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


def _value_cluster(value):
    """Round a measured value so a reprint with the same figure clusters."""
    if value is None:
        return None
    value = float(value)
    if value == 0:
        return 0.0
    magnitude = int(floor(log10(abs(value))))
    if magnitude > 2:
        step = 10 ** (magnitude - 2)
        return round(value / step) * step
    return round(value, 3)


def _evidence_key(item):
    return (item['metric'], item['unit'], _value_cluster(item.get('value')),
            item['period'] or '')


def _named_seller(item):
    if item.get('scope') != 'выборка отдельной компании':
        return ''
    excerpt = item.get('excerpt') or ''
    match = _SELLER_MEASUREMENT.search(excerpt)
    if not match:
        text = item.get('text') or ''
        position = text.find(excerpt) if excerpt else -1
        if position > 0:
            previous = text[max(0, position - 160):position].rstrip(' \t')
            match = next((candidate for candidate in _SELLER_REPORT.finditer(previous)
                          if candidate.end() == len(previous)), None)
    return ' '.join(match['name'].strip('«»"').casefold().split()) if match else ''


def _evidence_quality(publishers, events):
    if not events:
        return 'no_measurements'
    if publishers >= 2 and events >= 2:
        return 'corroborated'
    if publishers >= 2:
        return 'same_event_multiple_publishers'
    if events >= 2:
        return 'same_publisher_multiple_events'
    return 'single_publication'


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
        priority = (not fact.get('approximate'), fact['fact_date'], -fact['source_id'])
        if current is None or priority > (not current.get('approximate'), current['fact_date'], -current['source_id']):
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
        values = {}
        approximate = False
        for pid, items in groups.items():
            exact = {entry['value'] for entry in items if not entry.get('approximate')}
            approximate |= any(entry['value'] not in exact for entry in items)
            values[pid] = median({entry['value'] for entry in items})
        precision = APPROXIMATE_WEIGHT if approximate else 1
        for pid, value in values.items():
            items = groups[pid]
            day = max(item['fact_date'] for item in items)
            comparisons[pid, key[0]].append({
                'metric': key[1], 'unit': key[2], 'period': key[3], 'value': value,
                'cohort': values, 'sample': len(values), 'source_ids': _evidence_ids(items),
                'approximate': approximate,
                'signal': _median_rank(value, list(values.values())) * _freshness(day, as_of) * precision,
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
        for item in sorted(changes, key=lambda row: (not row['limited_scope'], not row.get('approximate'),
                                                     row['fact_date'], -row['source_id']), reverse=True):
            identity = (item['metric'], item['period'] or item['fact_date'].isoformat(),
                        item['change'], item['measured'])
            unique_changes.setdefault(identity, item)
        changes = list(unique_changes.values())
        signals = []
        for item in changes:
            change = item['change']
            strength = change / (abs(change) + CHANGE_SCALE) if item['measured'] else .25 * change
            scope = .5 if item['limited_scope'] else 1
            precision = APPROXIMATE_WEIGHT if item.get('approximate') else 1
            signals.append(strength * scope * precision * _freshness(item['fact_date'], as_of))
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
        # A reprint of one statistic by several outlets is one event, not
        # several independent confirmations. Cluster comparable measured facts
        # by metric, unit, rounded value and period; each cluster keeps the
        # publishers that reported it.
        clusters = defaultdict(set)
        exact_clusters = defaultdict(set)
        originals, exact_originals = {}, {}
        measurements, sellers = [], defaultdict(set)
        for item in observed:
            if item['measured'] and type(item['value']) in (int, float) and isfinite(item['value']):
                key, seller = _evidence_key(item), _named_seller(item)
                measurements.append((item, key, seller))
                if seller:
                    sellers[key].add(seller)
        for item, key, seller in measurements:
            # A matching volume is insufficient to merge two expressly named
            # sellers. An unattributed mention adds no independent event here.
            if len(sellers[key]) > 1:
                if not seller:
                    continue
                key = (*key, seller)
            clusters[key].add(item['publisher'])
            if item['publisher']:
                origin = (item.get('published_at') or item['fact_date'].isoformat(),
                          item['source_id'], item['publisher'])
                originals[key] = min(originals.get(key, origin), origin)
            if not item.get('approximate'):
                exact_clusters[key].add(item['publisher'])
                if item['publisher']:
                    exact_originals[key] = min(exact_originals.get(key, origin), origin)
        measured_publishers = sorted({publisher for group in clusters.values() for publisher in group if publisher})
        exact_publishers = sorted({publisher for group in exact_clusters.values() for publisher in group if publisher})
        independent_events = len(clusters)
        origin_publishers = {entry[2] for entry in originals.values()}
        exact_origin_publishers = sorted({entry[2] for entry in exact_originals.values()})
        by_product[pid].append({
            'country': country, 'index': index, 'dimensions': dimensions,
            'level': level_inputs,
            'change': [{'source_id': item['source_id'], 'metric': item['metric'], 'period': item['period'],
                        'value': item['value'], 'direction': item['change'], 'signal': signal,
                        'scope': item.get('scope', ''), 'approximate': bool(item.get('approximate'))}
                       for item, signal in zip(changes, signals)],
            'trade': trade, 'activity_sources': _evidence_ids(observed),
            'independent_publishers': len(measured_publishers),
            'independent_events': independent_events,
            'exact_events': len(exact_clusters),
            'exact_publishers': len(exact_publishers),
            'exact_corroborated': len(exact_origin_publishers) >= 2,
            'exact_origin_publishers': exact_origin_publishers,
            'approximate': (any(item['approximate'] for item in level_inputs)
                            or any(item.get('approximate') for item in changes)
                            or bool(dimensions and trade and trade['approximate'])),
            'evidence_quality': _evidence_quality(
                len(origin_publishers) if independent_events >= 2 else len(measured_publishers), independent_events),
            'evidence_publishers': measured_publishers, 'exact_evidence_publishers': exact_publishers,
            'measured': bool(clusters), 'contradictory': contradictory,
        })

    results = {}
    for pid, markets in by_product.items():
        markets.sort(key=lambda item: item['country'])
        contradicts = any(item['contradictory'] for item in markets)
        covered = len(markets) == len(selected_countries)
        corroborated = all(item['exact_corroborated'] for item in markets)
        confidence = ('высокая' if covered and corroborated and not contradicts
                      and all(item['level'] and not item['approximate'] for item in markets)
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
