"""Demand ranking must not invent a neutral index for missing measurements."""
from datetime import date, timedelta

from sales_manager.research.demand_index import market_index

DAY = date(2026, 11, 30)


def fact(pid, country='Россия', metric='sales', value=10, *, change=None,
         measured=True, comparable=True, source_id=None, event_key=None, publisher=None):
    return dict(product_id=pid, country=country, metric=metric, value=value,
                change=change, measured=measured, comparable=comparable,
                source_id=source_id or pid, event_key=event_key or f'{pid}:{metric}',
                unit='USD' if metric == 'imports' else 'units', period='2026-11',
                fact_date=DAY, limited_scope=False,
                publisher=publisher or f'publisher-{pid}')


def test_qualitative_interest_and_incompatible_volume_are_not_scored():
    facts = [fact(1, metric='public_signal', value=None, change=1, measured=False),
             fact(2, metric='orders'), fact(3, metric='sales')]
    result = market_index(facts, ['Россия'], DAY)
    assert len(result) == 3
    assert all(row['demand_percent'] is None for row in result.values())
    assert all(row['index_inputs'] for row in result.values())


def test_measured_neutral_is_not_the_same_as_missing():
    result = market_index([fact(1, metric='sales_growth', value=0, change=0)], ['Россия'], DAY)
    assert result[1]['demand_percent'] == 50
    assert result[1]['index_inputs'][0]['dimensions'] == {'change': 0}


def test_comparable_sales_order_and_partial_country_coverage():
    facts = [fact(1, value=100), fact(2, value=200)]
    alone = market_index(facts, ['Россия'], DAY)
    together = market_index(facts, ['Россия', 'Казахстан'], DAY)
    assert alone[2]['demand_percent'] > alone[1]['demand_percent']
    assert all(together[pid]['demand_percent'] == alone[pid]['demand_percent'] for pid in alone)
    assert all(together[pid]['country_coverage'] == .5 for pid in alone)
    assert together[2]['demand_percent'] > together[1]['demand_percent']
    assert market_index(facts, ['Казахстан'], DAY) == {}
    assert market_index([fact(1, 'Германия', metric='sales_growth', change=5)], ['DE'], DAY) == {}


def test_approximate_volume_reduces_the_comparison_signal_until_exactly_reported():
    first, second = fact(1, value=20), fact(2, value=100)
    precise = market_index([first, second], ['Россия'], DAY)
    approximate = {**second, 'approximate': True}
    estimated = market_index([first, approximate], ['Россия'], DAY)
    assert 50 < estimated[2]['demand_percent'] < precise[2]['demand_percent']
    assert precise[1]['demand_percent'] < estimated[1]['demand_percent'] < 50
    assert estimated[2]['index_inputs'][0]['level'][0]['approximate'] is True
    assert market_index([first, approximate, second], ['Россия'], DAY) == precise


def test_approximate_change_reduces_positive_and_negative_evidence_symmetrically():
    for change, expected_exact, expected_estimated in ((20, 72.2, 66.7), (-20, 27.8, 33.3)):
        measured = fact(1, metric='sales_growth', value=change, change=change)
        exact = market_index([measured], ['Россия'], DAY)[1]
        estimated = market_index([{**measured, 'approximate': True}], ['Россия'], DAY)[1]
        assert exact['demand_percent'] == expected_exact
        assert estimated['demand_percent'] == expected_estimated
        assert estimated['index_inputs'][0]['change'][0]['signal'] == .75 * exact['index_inputs'][0]['change'][0]['signal']


def test_index_uses_relative_weights_of_the_available_dimensions():
    levels = [fact(1, value=100), fact(2, value=20)]
    changes = [fact(1, metric='sales_growth', value=25, change=25)]
    imports = [fact(1, metric='imports', value=100), fact(2, metric='imports', value=200)]
    full = market_index([*levels, *changes, *imports], ['Россия'], DAY)[1]
    assert full['index_inputs'][0]['dimensions'] == {'level': .25, 'change': .5, 'trade': -.25}
    assert full['demand_percent'] == 63.1
    no_level = market_index([*changes, *imports], ['Россия'], DAY)[1]
    assert no_level['demand_percent'] == 64.3
    assert market_index(changes, ['Россия'], DAY)[1]['demand_percent'] == 75


def test_freshness_halves_the_signal_after_180_days():
    growth = fact(1, metric='sales_growth', value=25, change=25)
    later = DAY + timedelta(days=180)
    full = market_index([growth], ['Россия'], later)[1]
    assert full['demand_percent'] == 62.5
    limited = market_index([{**growth, 'limited_scope': True, 'approximate': True}], ['Россия'], later)[1]
    assert limited['index_inputs'][0]['dimensions']['change'] == .5 * .5 * .5 * .75
    assert limited['demand_percent'] == 54.7


def test_equal_change_reprints_choose_newest_evidence_in_any_order():
    old = {**fact(1, metric='sales_growth', value=25, change=25), 'fact_date': DAY - timedelta(days=20)}
    new = fact(1, metric='sales_growth', value=25, change=25, event_key='new', source_id=2)
    first = market_index([old, new], ['Россия'], DAY)[1]
    second = market_index([new, old], ['Россия'], DAY)[1]
    assert first == second
    assert first['demand_percent'] == 75
    assert [row['source_id'] for row in first['index_inputs'][0]['change']] == [2]


def test_imports_alone_or_with_qualitative_claim_are_not_demand():
    result = market_index([fact(1, metric='imports'), fact(2, metric='imports', value=500),
                           fact(2, metric='public_signal', value=None, measured=False, change=1)],
                          ['Россия'], DAY)
    assert 1 not in result
    assert result[2]['demand_percent'] is None


def test_same_event_is_not_counted_twice():
    base = [fact(1, value=20), fact(2, value=100)]
    duplicate = fact(1, value=999, source_id=99)
    assert market_index(base, ['Россия'], DAY) == market_index([*base, duplicate], ['Россия'], DAY)


def test_nonfinite_numeric_claim_cannot_create_index():
    result = market_index([fact(1, value=float('inf')), fact(2, value=100)], ['Россия'], DAY)
    assert all(row['demand_percent'] is None for row in result.values())


def test_reprints_of_one_statistic_are_one_event_not_two_confirmations():
    facts = [fact(1, value=20, source_id=1, event_key='first', publisher='first.test'),
             fact(1, value=20, source_id=2, event_key='second', publisher='second.test')]
    market = market_index(facts, ['Россия'], DAY)[1]['index_inputs'][0]
    assert market['independent_publishers'] == 2
    assert market['independent_events'] == 1
    assert market['evidence_quality'] == 'same_event_multiple_publishers'


def test_distinct_measured_statistics_can_corroborate_each_other():
    facts = [fact(1, value=20, source_id=1, event_key='first', publisher='first.test'),
             fact(1, value=25, source_id=2, event_key='second', publisher='second.test')]
    market = market_index(facts, ['Россия'], DAY)[1]['index_inputs'][0]
    assert market['independent_events'] == 2
    assert market['evidence_quality'] == 'corroborated'


def test_one_publisher_with_two_values_is_not_independent_corroboration():
    facts = [fact(1, value=20, source_id=1, event_key='first', publisher='same.test'),
             fact(1, value=25, source_id=2, event_key='second', publisher='same.test')]
    market = market_index(facts, ['Россия'], DAY)[1]['index_inputs'][0]
    assert market['independent_events'] == 2
    assert market['evidence_quality'] == 'same_publisher_multiple_events'


def test_high_confidence_requires_exact_measurements_from_two_publishers():
    facts = [
        fact(1, value=20, publisher='office.test'),
        fact(1, metric='sales_growth', value=25, change=25, publisher='office.test'),
        fact(2, value=100),
    ]
    mention = fact(1, metric='public_signal', value=None, measured=False,
                   source_id=3, publisher='news.test')
    mentioned = market_index([*facts, mention], ['Россия'], DAY)[1]
    market, = mentioned['index_inputs']
    assert mentioned['confidence'] == 'средняя'
    assert market['evidence_publishers'] == ['office.test']
    assert market['independent_publishers'] == market['exact_publishers'] == 1
    assert market['activity_sources'] == [1, 3]

    estimate = {**fact(1, value=20, source_id=3, event_key='separate-copy', publisher='news.test'),
                'approximate': True}
    estimated = market_index([*facts, estimate], ['Россия'], DAY)[1]
    market, = estimated['index_inputs']
    assert estimated['confidence'] == 'средняя'
    assert market['independent_events'] == market['exact_events'] == 2
    assert market['independent_publishers'] == 2
    assert market['exact_publishers'] == 1
    assert market['exact_evidence_publishers'] == ['office.test']

    measured = {**estimate, 'approximate': False, 'value': 21}
    confirmed = market_index([*facts, measured], ['Россия'], DAY)[1]
    assert confirmed['confidence'] == 'высокая'
    assert confirmed['index_inputs'][0]['exact_evidence_publishers'] == ['news.test', 'office.test']
