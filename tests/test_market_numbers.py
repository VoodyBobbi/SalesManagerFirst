import pytest
from sales_manager.research.market_numbers import NUMBER, parse_number


@pytest.mark.parametrize(('raw', 'context', 'expected'), [
    ('5,000', '5,000 smartphones sold', 5000),
    ('1,234,567', 'sales', 1234567),
    ('1,234.50', 'sales', 1234.5),
    ('1.234,50', 'продажи', 1234.5),
    ('1,5', 'продажи', 1.5),
    ('1,500', 'продажи', 1.5),
    ('1.500', 'sales', 1.5),
    ('15\u202f000', 'продажи', 15000),
    ('1,234', '', None),
    ('5,000', 'продажи 5,000 units', None),
    ('0,123', 'sales', 0.123),
    ('12,34,567', 'sales', None),
    ('1,23.45', 'sales', None),
    ('1.2.3', 'sales', None),
    ('NaN', 'sales', None),
])
def test_number_parsing(raw, context, expected):
    assert parse_number(raw, context) == expected


def test_complete_number_is_not_split_into_misleading_values():
    assert NUMBER.findall('In 2026 sales reached 1,234.50 USD.') == ['2026', '1,234.50']
    assert NUMBER.findall('За 2026 год продано 15 000 единиц.') == ['2026', '15 000']
    assert NUMBER.findall('Продажи 1,5 млн.') == ['1,5']


@pytest.mark.parametrize(('raw', 'context', 'expected'), [
    ('5.000', 'Verkäufe: 5.000 Stück', 5000),
    ('1,500', 'ventes de vélos', 1.5),
    ('5.000', 'ventas', 5000),
    ('5.000', 'sales ventas', None),
])
def test_continental_numeric_notation(raw, context, expected):
    assert parse_number(raw, context) == expected
