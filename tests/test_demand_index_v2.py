"""Demand ranking must not invent a neutral index for missing measurements."""
from datetime import date

from sales_manager.research.demand_index import market_index

DAY = date(2026, 11, 30)


def fact(pid, country='Россия', metric='sales', value=10, *, change=None,
         measured=True, comparable=True, source_id=None, event_key=None):
    return dict(product_id=pid, country=country, metric=metric, value=value,
                change=change, measured=measured, comparable=comparable,
                source_id=source_id or pid, event_key=event_key or f'{pid}:{metric}',
                unit='USD' if metric == 'imports' else 'units', period='2026-11',
                fact_date=DAY, limited_scope=False, publisher=f'publisher-{pid}')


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
